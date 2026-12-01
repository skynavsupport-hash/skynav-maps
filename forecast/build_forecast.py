#!/usr/bin/env python3
"""SkyNav forecast tiles from ECMWF IFS open data.

Downloads the latest ECMWF IFS run (0.25°, free and open under CC BY 4.0: "Adapted from ECMWF IFS Forecast Data
by ECMWF, licensed under CC BY 4.0, available at https://data.ecmwf.int/forecasts/"), keeps India, works out the
lift top (ECMWF's free data has no boundary layer height), and writes 2° × 2° tiles as JSON plus an index:

  out/index.json             which run, its times, the area and the fields
  out/t/<lat>_<lon>.json     one tile: 9 × 9 points (0.25° apart, edges shared with the neighbours)

The SkyNav server answers the website's (and later the app's) forecast requests from these, in Open-Meteo's
format, so pilots' browsers don't each ask Open-Meteo. Run by .github/workflows/forecast.yml twice a day.

  python build_forecast.py out/             the latest run from ECMWF
  python build_forecast.py out/ --grib a.grib2 b.grib2   from GRIB files already on disk (tests)
"""
import json, math, os, sys, time, datetime
import numpy as np

LAT0, LAT1, LON0, LON1 = 6, 38, 66, 98      # India and around (2° tiles: 16 × 16)
TILE, D = 2, 0.25
STEPS = list(range(0, 97, 3))               # 4 days, every 3 h (what the open data has up to 144 h)
LEVELS = [925, 850, 700, 600, 500]          # pressure levels (hPa): temperatures for the lift top
WIND_LEVELS = [925, 850, 700]               # winds and heights kept (what the Task Builder uses)
SFC = ["10u", "10v", "2t", "2d", "lcc", "ssrd"]
PL = ["u", "v", "gh", "t"]
G = 9.80665


def grid_axes():
    lats = np.round(np.arange(LAT0, LAT1 + D / 2, D), 4)
    lons = np.round(np.arange(LON0, LON1 + D / 2, D), 4)
    return lats, lons


def crop(msg_values, keys, lats, lons):
    """The values of one GRIB field on our grid (lats south→north, lons west→east)."""
    ni, nj = keys["Ni"], keys["Nj"]
    la1, lo1 = keys["latitudeOfFirstGridPointInDegrees"], keys["longitudeOfFirstGridPointInDegrees"]
    di, dj = keys["iDirectionIncrementInDegrees"], keys["jDirectionIncrementInDegrees"]
    jpos = keys.get("jScansPositively", 0)
    v = np.asarray(msg_values, dtype=np.float32).reshape(nj, ni)
    rows = np.round(((lats - la1) / dj) if jpos else ((la1 - lats) / dj)).astype(int)
    cols = np.round(((lons - lo1) % 360) / di).astype(int) % ni
    return v[np.ix_(rows, cols)]


def read_gribs(paths, lats, lons):
    """{(shortName, level, step): 2-D array} for our grid."""
    from eccodes import codes_grib_new_from_file, codes_get, codes_get_values, codes_release
    out = {}
    for p in paths:
        with open(p, "rb") as f:
            while True:
                h = codes_grib_new_from_file(f)
                if h is None:
                    break
                try:
                    keys = {k: codes_get(h, k) for k in ("shortName", "level", "step", "Ni", "Nj", "latitudeOfFirstGridPointInDegrees",
                                                          "longitudeOfFirstGridPointInDegrees", "iDirectionIncrementInDegrees",
                                                          "jDirectionIncrementInDegrees", "jScansPositively", "typeOfLevel")}
                    sn = keys["shortName"]
                    lev = int(keys["level"]) if keys["typeOfLevel"] == "isobaricInhPa" else 0
                    out[(sn, lev, int(keys["step"]))] = crop(codes_get_values(h), keys, lats, lons)
                    if "date" not in out:
                        out["date"] = (codes_get(h, "dataDate"), codes_get(h, "dataTime"))
                finally:
                    codes_release(h)
    return out


def download(tmp):
    """The latest run's fields from ECMWF (only those we use: the open-data client reads just their parts)."""
    from ecmwf.opendata import Client
    c = Client(source="ecmwf", model="ifs", resol="0p25")
    run = c.latest(type="fc", step=STEPS[-1], param="2t")
    print("latest run", run, flush=True)
    files = []
    for name, req in [("sfc", dict(param=SFC)), ("pl", dict(param=PL, levelist=LEVELS)), ("oro", dict(param=["z"], step=[0]))]:
        target = os.path.join(tmp, name + ".grib2")
        r = dict(date=run.strftime("%Y%m%d"), time=run.hour, type="fc", stream="oper", step=STEPS, target=target)
        r.update(req)
        for attempt in range(4):
            try:
                c.retrieve(**r)
                break
            except Exception as e:   # the data portal can be busy: wait and try again
                print("retrieve", name, "failed:", e, flush=True)
                time.sleep(60 * (attempt + 1))
        else:
            raise SystemExit("could not download " + name)
        files.append(target)
    return files


def lift_top(zg, t2k, d2k, lev_gh, lev_t):
    """Height above the ground where a thermal stops (the "lift top"), from the temperatures at each height.

    A parcel 1 °C warmer than the 2 m air rises along the dry adiabat (9.8 °C per km); it stops where it's no longer
    warmer than the air around. The air between the ground and the pressure levels above it is taken as straight
    lines between those points. Arrays: zg (ground, m), t2k/d2k (K), lev_gh/lev_t (levels × points, m and K)."""
    npt = zg.shape[0]
    top = np.zeros(npt, dtype=np.float32)
    for k in range(npt):
        z0 = zg[k] + 2.0
        prof = [(z0, t2k[k])] + sorted((float(lev_gh[i][k]), float(lev_t[i][k])) for i in range(len(lev_gh)) if lev_gh[i][k] > z0 + 20)
        tp0 = t2k[k] + 1.0
        h = 0.0
        for (za, ta), (zb, tb) in zip(prof, prof[1:]):
            # parcel minus air at both ends of this layer
            fa = (tp0 - 0.0098 * (za - z0)) - ta
            fb = (tp0 - 0.0098 * (zb - z0)) - tb
            if fa > 0 and fb <= 0:
                h = za + (zb - za) * fa / (fa - fb) - zg[k]
                break
            if fa <= 0:
                h = za - zg[k]
                break
        else:
            h = prof[-1][0] - zg[k] if len(prof) > 1 else 0.0
        top[k] = max(0.0, min(5000.0, h))
    return top


def build(fields, out_dir):
    lats, lons = grid_axes()
    nj, ni = len(lats), len(lons)
    dd, tt = fields["date"]
    t0 = int(datetime.datetime.strptime("%08d%04d" % (int(dd), int(tt)), "%Y%m%d%H%M").replace(tzinfo=datetime.timezone.utc).timestamp())
    steps = [s for s in STEPS if ("2t", 0, s) in fields]
    if len(steps) < 5:
        raise SystemExit("too few steps in the data: %s" % steps)
    zg = fields[("z", 0, 0)] / G if ("z", 0, 0) in fields else np.zeros((nj, ni), np.float32)

    def f(sn, lev, s):
        a = fields.get((sn, lev, s))
        return a if a is not None else np.full((nj, ni), np.nan, np.float32)

    out = {k: [] for k in ["u10", "v10", "t2", "d2", "lcc", "sw", "top"] + ["%s%d" % (p, l) for l in WIND_LEVELS for p in ("u", "v", "gh")]}
    prev_ssrd = None
    for i, s in enumerate(steps):
        out["u10"].append(f("10u", 0, s)); out["v10"].append(f("10v", 0, s))
        t2, d2 = f("2t", 0, s), f("2d", 0, s)
        out["t2"].append(t2 - 273.15); out["d2"].append(d2 - 273.15)
        out["lcc"].append(f("lcc", 0, s) * 100.0)
        ss = f("ssrd", 0, s)   # accumulated since the start of the run (J/m²): the mean of the last 3 h, W/m²
        out["sw"].append(np.zeros_like(ss) if prev_ssrd is None else np.maximum(0, (ss - prev_ssrd) / ((s - steps[i - 1]) * 3600.0)))
        prev_ssrd = ss
        for l in WIND_LEVELS:
            out["u%d" % l].append(f("u", l, s)); out["v%d" % l].append(f("v", l, s)); out["gh%d" % l].append(f("gh", l, s))
        lgh = np.stack([f("gh", l, s).ravel() for l in LEVELS]); lt = np.stack([f("t", l, s).ravel() for l in LEVELS])
        out["top"].append(lift_top(zg.ravel(), t2.ravel(), d2.ravel(), lgh, lt).reshape(nj, ni))
    # stored as whole numbers: wind and temperature ×10 (0.1 m/s, 0.1 °C), the rest as they are
    scale = {"u10": 10, "v10": 10, "t2": 10, "d2": 10, "lcc": 1, "sw": 1, "top": 1}
    for l in WIND_LEVELS:
        scale["u%d" % l] = scale["v%d" % l] = 10; scale["gh%d" % l] = 1
    arr = {k: np.stack(v) for k, v in out.items()}   # steps × lat × lon

    os.makedirs(os.path.join(out_dir, "t"), exist_ok=True)
    tiles = 0
    per = int(TILE / D)
    for la in range(LAT0, LAT1, TILE):
        for lo in range(LON0, LON1, TILE):
            j0, i0 = int(round((la - LAT0) / D)), int(round((lo - LON0) / D))
            sl = np.s_[:, j0:j0 + per + 1, i0:i0 + per + 1]
            tile = {"v": 1, "t0": t0, "steps": steps, "lat0": la, "lon0": lo, "d": D, "n": per + 1,
                    "el": [int(round(x)) for x in zg[j0:j0 + per + 1, i0:i0 + per + 1].ravel()],
                    "f": {k: [None if not np.isfinite(x) else int(round(x * scale[k])) for x in a[sl].ravel()] for k, a in arr.items()},
                    "scale": scale}
            with open(os.path.join(out_dir, "t", "%d_%d.json" % (la, lo)), "w") as fh:
                json.dump(tile, fh, separators=(",", ":"))
            tiles += 1
    index = {"v": 1, "t0": t0, "run": datetime.datetime.fromtimestamp(t0, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
             "steps": steps, "d": D, "tile": TILE, "lat": [LAT0, LAT1], "lon": [LON0, LON1], "levels": WIND_LEVELS,
             "made": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
             "source": "Adapted from ECMWF IFS Forecast Data by ECMWF, licensed under CC BY 4.0 (https://data.ecmwf.int/forecasts/)",
             "fields": sorted(arr.keys())}
    with open(os.path.join(out_dir, "index.json"), "w") as fh:
        json.dump(index, fh, separators=(",", ":"))
    print("wrote", tiles, "tiles for run", index["run"], "steps", steps[0], "…", steps[-1], flush=True)


if __name__ == "__main__":
    out_dir = sys.argv[1] if len(sys.argv) > 1 else "out"
    lats, lons = grid_axes()
    if "--grib" in sys.argv:
        paths = sys.argv[sys.argv.index("--grib") + 1:]
    else:
        tmp = os.path.join(out_dir, "_grib"); os.makedirs(tmp, exist_ok=True)
        paths = download(tmp)
    fields = read_gribs(paths, lats, lons)
    build(fields, out_dir)
    if "--grib" not in sys.argv:
        for p in paths:
            os.remove(p)
        os.rmdir(os.path.join(out_dir, "_grib"))

