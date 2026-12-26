"""Випадкові історії зміни лідера: тривоги, які бачить не кожен вузол, упізнання, рішення, зірвані підвищення. Після кожного
кроку: рішення не дійшло до цілі, про яку його не ухвалювали, рядок журналу описує одну ціль, лідер показує все нерозглянуте.
Більше історій: DRONEWATCH_HISTORIES=1000-1200."""
import os
import random

import pytest

from dronewatch.service.journal import DEDUP_NEAR_M
from dronewatch.service.store import StoreError
from test_ha_engine import rows
from test_open_critical import ALERT, build

UNKNOWN = (None, "unknown")
KINDS = [("alpha", "friend"), ("bravo", "enemy"), ("charlie", "enemy"), UNKNOWN]
FIRST, LAST = map(int, os.environ.get("DRONEWATCH_HISTORIES", "0-30").split("-"))


class History:
    def __init__(self, seed: int, path) -> None:
        self.rnd, self.path = random.Random(seed), path
        self.nodes = [build(path, standby=True) for _ in range(self.rnd.choice([2, 2, 3]))]
        self.now = self.nodes[0].clock.now
        self.targets = [(15.0 * i if self.rnd.random() < 0.7 else self.rnd.choice([0.0, 20.0, 45.0, 90.0]), self.rnd.choice(KINDS))
                        for i in range(self.rnd.randint(2, 3))]   # (місце, хто це насправді)
        self.named = [set() for _ in self.nodes]   # цілі, які вузол уже впізнав
        self.leader, self.epoch = None, 0
        self.decisions: list[tuple] = []   # (інцидент, ціль на картці, за кого її тоді мали)
        self.log: list[tuple] = []
        self.promote(0, 0)   # початок, з якого картки й сходяться на спільному номері: кожну ціль бачив лише один вузол
        for target in range(len(self.targets)):
            self.alert(target % len(self.nodes), target, only=True)
        self.promote(1, 0)

    def step(self) -> None:
        self.now += self.rnd.choice([0, 0, 0.5, 2])
        for n in self.nodes:
            n.clock.now = self.now
        action = self.rnd.choices([self.alert, self.promote, self.identify, self.review, self.crash], [1, 4, 4, 4, 2])[0]
        action(self.rnd.randrange(len(self.nodes)), self.rnd.randrange(len(self.targets)))

    def alert(self, node: int, target: int, only: bool = False) -> None:
        seen = [node] if only else [n for n in range(len(self.nodes)) if self.rnd.random() < 0.4] or [node]
        self.log.append(("alert", target, seen))
        for n in seen:
            place, kind = self.targets[target]
            model, side = kind if target in self.named[n] else UNKNOWN
            card = {**ALERT, "ts": self.now, "track_id": n * 1000 + target, "pos": [place, 0.0, 50.0], "model": model, "side": side}
            self.nodes[n].journal.show([card])
            self.nodes[n].journal.record([card])

    def promote(self, node: int, _target: int) -> None:
        self.log.append(("promote", node))
        if self.leader is not None:
            self.nodes[self.leader].deactivate()
        self.leader, self.epoch = None, self.epoch + 1
        self.nodes[node].activate(str(self.path), self.epoch)
        self.leader = node

    def crash(self, node: int, target: int) -> None:
        """Підвищення, що може зірватись на одному з перших записів."""
        journal, left = self.nodes[node].journal, self.rnd.randint(0, 2)
        insert = journal._insert_incident

        def flaky(*args, **kw):
            nonlocal left
            left -= 1
            if left < 0:
                raise StoreError("OperationalError")
            return insert(*args, **kw)

        journal._insert_incident = flaky
        try:
            self.promote(node, target)
        except StoreError:
            self.log.append(("failed", node))
        finally:
            del journal._insert_incident

    def identify(self, node: int, target: int) -> None:
        model, side = self.targets[target][1]
        if model is not None:
            self.log.append(("identify", node, target))
            self.named[node].add(target)
            self.nodes[node].journal.backfill_models({node * 1000 + target}, lambda _: {"model": model, "model_name": model, "side": side})

    def review(self, _node: int, _target: int) -> None:
        cards = [a for a in self.nodes[self.leader].alerts if a["id"]] if self.leader is not None else []
        if cards:
            card, status = self.rnd.choice(cards), self.rnd.choice(["dismissed", "confirmed"])
            self.log.append(("review", card["id"], card["track_id"], status))
            self.decisions.append((card["id"], card["track_id"] % 1000, (card["model"], card["side"])))
            assert self.nodes[self.leader].review_incident(card["id"], status, "op")

    def check(self) -> None:
        if self.leader is None:
            return
        shown = {a["id"] for a in self.nodes[self.leader].alerts}
        for rid, track, x, model, side, status in rows(self.path, "SELECT id, track_id, x, model, side, status FROM incidents"):
            place, kind = self.targets[track % 1000]
            assert x == place and (model, side) in (UNKNOWN, kind), f"рядок {rid} описує дві цілі"
            assert status != "new" or rid in shown, f"нерозглянутого {rid} нема на екрані лідера"
        for node in self.nodes:
            for a in node.alerts:
                mine = a["track_id"] % 1000
                assert a["status"] == "new" or any(
                    rid == a["id"] and (target == mine or (kind == (a["model"], a["side"])
                                                           and abs(self.targets[target][0] - a["pos"][0]) <= DEDUP_NEAR_M))
                    for rid, target, kind in self.decisions), f"ціль {mine} закрито чужим рішенням, інцидент {a['id']}"


@pytest.mark.parametrize("seed", range(FIRST, LAST))
def test_a_decision_never_reaches_another_target(tmp_path, seed):
    h = History(seed, tmp_path / "ha.db")
    try:
        for _ in range(h.rnd.randint(6, 14)):
            h.step()
            h.check()
    except AssertionError as e:
        pytest.fail(f"{e}\nцілі {h.targets}\n" + "\n".join(map(str, h.log)))
    finally:
        for n in h.nodes:
            n.close()
