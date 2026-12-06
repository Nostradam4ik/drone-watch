"""Ймовірність виявлення й шум датчика залежно від відстані та розміру дрона.

Радарне рівняння: відношення сигнал/шум падає як R⁴ (радар: сигнал іде до цілі й назад) або R² (RF і звук: датчик приймає
випромінювання самого дрона). Ціль флуктуює (модель Swerling I, звичайна для малих дронів): для одного виявлення з
квадратичним детектором Pd = Pfa^(1/(1+SNR)). Калібрування: на дальності max_range датчика, для еталонного дрона, Pd
дорівнює pd з каталогу. Тобто ні дальність, ні pd не змінюють сенсу, лише Pd тепер росте ближче й падає далі.

Що з даташитів, а що припущення:
- закон R⁴ для радара підтверджує даташит Blighter A400: дальності для ЕПР 0,01, 0,1, 1 і 10 м² відносяться рівно як корінь
  четвертого степеня з ЕПР (2,73, 4,87, 8,66, 15,4 км);
- класи розміру й їхня відносна помітність (SIZES) з таблиці IRIS (реальні випробування): нано 249 г 1,1 км, мікро 0,9 кг
  3,1 км, міні 2,9 кг 3,7 км, малі (літаки, шахеди) 7,6 км; помітність ∝ R⁴, тож нано = (1,1/3,1)⁴;
- еталонний дрон для max_range кожного датчика це мікро (IRIS: прямо; EchoGuard і Blighter: DJI Phantom, близький до мікро,
  припущення; узагальнені датчики: припущення);
- Pfa = 1e-6 на елемент розділення (типове значення з підручників, у даташитах його немає), pd на max_range з каталогу
  (теж припущення, у даташитах ймовірності при дальності не вказано);
- для RF і звуку розмір дрона не враховуємо (Pd залежить від того, що дрон випромінює, а не від ЕПР);
- шум: точність із даташита вважаємо найкращою (вона не стає кращою ближче); коли сигнал слабший, ніж для еталонного дрона
  на max_range, похибка росте як 1/√SNR (класична оцінка точності за кутом і дальністю)."""
import math

import numpy as np
from numpy.typing import ArrayLike, NDArray

PFA = 1e-6
SIZES: dict[str, float] = {
    "nano": (1100 / 3100) ** 4,    # ≈ 0,016: DJI Mini та подібні до 250 г
    "micro": 1.0,                  # еталон: 0,9 кг (DJI Mavic, Phantom)
    "mini": (3700 / 3100) ** 4,    # ≈ 2,0: 2-3 кг
    "small": (7600 / 3100) ** 4,   # ≈ 36: літаки й шахеди десятків кілограмів
}
REF_SIZE = "micro"
PD_SEEN = 0.5   # з якої ймовірності за скан клітинка покриття вважається такою, що датчик її бачить


def rel_of(model: str | None) -> float:
    """Відносна помітність дрона за ключем моделі з каталогу; невідома модель чи без моделі: як еталон."""
    from dronewatch.service.catalog import DRONES  # каталог це дані сервісу; імпорт тут, щоб fusion не залежав від нього на старті

    info = DRONES.get(model) if model else None
    return SIZES[info["size"]] if info else 1.0


def snr_ref(pd: float) -> float:
    """SNR, за якого Swerling I дає ймовірність pd при PFA."""
    return math.log(PFA) / math.log(pd) - 1.0


def snr(pd_ref: float, max_range: float, exponent: int, r: ArrayLike, rel: float = 1.0) -> NDArray[np.float64]:
    return snr_ref(pd_ref) * rel * (max_range / np.maximum(np.asarray(r, float), 1.0)) ** exponent


def pd(pd_ref: float, max_range: float, exponent: int, r: ArrayLike, rel: float = 1.0) -> NDArray[np.float64]:
    """Ймовірність виявлення за один скан. pd_ref >= 1 чи <= 0: стала (як у старих тестах і без калібрування)."""
    r = np.asarray(r, float)
    if pd_ref >= 1.0 or pd_ref <= 0.0:
        return np.full(r.shape, min(max(pd_ref, 0.0), 1.0))
    return np.power(PFA, 1.0 / (1.0 + snr(pd_ref, max_range, exponent, r, rel)))


def noise_scale(pd_ref: float, max_range: float, exponent: int, r: ArrayLike, rel: float = 1.0) -> NDArray[np.float64]:
    """У скільки разів похибка більша за даташит: 1, поки сигнал не слабший, ніж для еталона на max_range."""
    r = np.asarray(r, float)
    if pd_ref >= 1.0 or pd_ref <= 0.0:
        return np.ones(r.shape)
    return np.sqrt(np.maximum(1.0, snr_ref(pd_ref) / snr(pd_ref, max_range, exponent, r, rel)))
