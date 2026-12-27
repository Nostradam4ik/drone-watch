"""Випадкові історії зміни лідера: тривоги, які бачить не кожен вузол, упізнання, рішення, зірвані підвищення. Після кожного
кроку: рішення не дійшло до цілі, про яку його не ухвалювали, рядок журналу описує одну ціль, кадр лідера показує все
нерозглянуте і не розходиться з журналом.
Більше історій: DRONEWATCH_HISTORIES=1000-1200."""
import os
import random

import pytest

from dronewatch.service.journal import DEDUP_NEAR_M, DEDUP_WINDOW_S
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
        self.decisions: dict[int, tuple] = {}   # інцидент -> останнє рішення: (статус, ціль на картці, за кого її тоді мали)
        self.log: list[tuple] = []
        self.promote(0, 0)   # початок, з якого картки й сходяться на спільному номері: кожну ціль бачив лише один вузол
        for target in range(len(self.targets)):
            self.alert(target % len(self.nodes), target, only=True)
        self.promote(1, 0)

    def step(self) -> None:
        self.now += self.rnd.choice([0, 0, 0.5, 2, DEDUP_WINDOW_S + 1])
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
        """Підвищення, що може зірватись на одному з перших записів або не прочитати журналу."""
        journal, left = self.nodes[node].journal, self.rnd.randint(0, 2)
        insert = journal._insert_incident

        def flaky(*args, **kw):
            nonlocal left
            left -= 1
            if left < 0:
                raise StoreError("OperationalError")
            return insert(*args, **kw)

        def unread():
            raise StoreError("OperationalError")

        if self.rnd.random() < 0.5:
            journal._stored_alerts = unread
            left = 99
            self.log.append(("unread", node))
        journal._insert_incident = flaky
        try:
            self.promote(node, target)
        except StoreError:
            self.log.append(("failed", node))
        finally:
            del journal._insert_incident
            vars(journal).pop("_stored_alerts", None)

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
            self.decisions[card["id"]] = (status, card["track_id"] % 1000, (card["model"], card["side"]))
            assert self.nodes[self.leader].review_incident(card["id"], status, "op")

    def allowed(self, incident: int, status: str, target: int, kind: tuple) -> bool:
        """Чи пояснює status останнє рішення по інциденту: про цю саму ціль або про сусідню, яку тоді мали за таку саму."""
        said, about, then = self.decisions.get(incident, ("new", target, kind))
        near = abs(self.targets[about][0] - self.targets[target][0]) <= DEDUP_NEAR_M
        return status == said and (about == target or (then == kind and near))

    def check(self) -> None:
        if self.leader is None:
            return
        journal = self.nodes[self.leader].journal
        stored = {}
        for rid, track, x, model, side, status, ts in rows(self.path, "SELECT id, track_id, x, model, side, status, ts FROM incidents"):
            target, stored[rid] = track % 1000, (status, ts)
            assert x == self.targets[target][0] and (model, side) in (UNKNOWN, self.targets[target][1]), f"рядок {rid} описує дві цілі"
            assert self.allowed(rid, status, target, (model, side)), f"рядок {rid} має рішення про іншу ціль"
        journal.retry_pending()   # це робить кожен скан: після невдалого читання журнал читається знову
        shown = {a["id"]: a for a in journal.frame()["alerts"]}
        assert {rid for rid, (status, _) in stored.items() if status == "new"} <= set(shown), "на екрані не все нерозглянуте"
        for rid, a in shown.items():
            if rid:
                assert a["status"] == stored[rid][0], f"картка {rid} розійшлась із журналом"
                assert abs(a["ts"] - stored[rid][1]) <= DEDUP_WINDOW_S, f"картка {rid} привʼязана до давнішої тривоги"
                assert self.allowed(rid, a["status"], a["track_id"] % 1000, (a["model"], a["side"])), f"картка {rid}: чуже рішення"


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
