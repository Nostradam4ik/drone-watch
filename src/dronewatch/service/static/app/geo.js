// Локальна проєкція: градуси <-> метри (схід, північ) від точки origin на еліпсоїді WGS84. Те саме, число в число, що
// src/dronewatch/geo.py (його пояснення там): карта в браузері й сервер мають давати однакові метри. Модуль без залежностей від
// сторінки, тож його можна перевірити в Node (tests/test_geo.py).
const A = 6378137.0, F = 1 / 298.257223563, E2 = F * (2 - F), RAD = Math.PI / 180;

function ecef(lat, lon) {   // точка на поверхні еліпсоїда, радіани
  const n = A / Math.sqrt(1 - E2 * Math.sin(lat) ** 2);
  return [n * Math.cos(lat) * Math.cos(lon), n * Math.cos(lat) * Math.sin(lon), n * (1 - E2) * Math.sin(lat)];
}

export function makeFrame(lat0, lon0) {
  const sl = Math.sin(lat0 * RAD), cl = Math.cos(lat0 * RAD), so = Math.sin(lon0 * RAD), co = Math.cos(lon0 * RAD);
  const o = ecef(lat0 * RAD, lon0 * RAD);
  return {
    // (довгота, широта) -> [схід, північ], м
    toXY(lon, lat) {
      const [x, y, z] = ecef(lat * RAD, lon * RAD), dx = x - o[0], dy = y - o[1], dz = z - o[2];
      return [-so * dx + co * dy, -sl * co * dx - sl * so * dy + cl * dz];
    },
    // (схід, північ) -> [довгота, широта]
    toLL(e, n) {
      const px = o[0] - so * e - sl * co * n, py = o[1] + co * e - sl * so * n, pz = o[2] + cl * n, p = Math.hypot(px, py);
      let lat = Math.atan2(pz, p * (1 - E2));
      for (let i = 0; i < 4; i++) {
        const s = Math.sin(lat);
        lat = Math.atan2(pz + E2 * (A / Math.sqrt(1 - E2 * s * s)) * s, p);
      }
      return [Math.atan2(py, px) / RAD, lat / RAD];
    },
  };
}

// Кадр на одну точку origin: toLL викликається тисячі разів за кадр, а sin/cos origin не міняються.
let cached = null;
export function frameFor(origin) {
  if (!cached || cached.lat !== origin.lat || cached.lon !== origin.lon) cached = { lat: origin.lat, lon: origin.lon, f: makeFrame(origin.lat, origin.lon) };
  return cached.f;
}
