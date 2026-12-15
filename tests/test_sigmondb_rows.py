"""codar-sounder's sigmondb rows (tasks/chirp-registry/2026-11-12-codar-sigmondb-design.md).

The rows keep absolute time: a CPI starts wherever its anchor fell, the
replica starts at CPI start minus the TDMA offset, and an arrival's delay
folds the arrival of the sweep START (the replica's start minus half a sweep,
plus tau) into the sweep period from the UTC second.
A synthetic chirp at a known delay must come back at that delay, and the
search must see the whole period, ground wave included.
"""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pytest

from codar_sounder.core.dechirp import dechirp
from codar_sounder.core import sigmondb as sdb
from hamsci_dsp import sigmondb_rows as sr

FS = 64_000.0
KAPPA = -25_733.913      # CODAR 4.5 MHz down-chirp
SRF = 1.0
N = int(FS / SRF)


def _signal(delay_s, n_sweeps=8, start_into_sweep_s=0.0, snr_amp=1.0, seed=0):
    """Received chirp: the radar's sweeps start on the UTC second; our first
    sample lands start_into_sweep_s after one of them; the path adds delay_s.
    Each sweep spans the band around the centre, so it crosses the centre at
    mid-sweep (the golden captures; hamsci-dsp's waveform)."""
    t = np.arange(n_sweeps * N) / FS + start_into_sweep_s - delay_s
    tin = np.mod(t, 1.0 / SRF) - 0.5 / SRF
    s = snr_amp * np.exp(1j * np.pi * KAPPA * tin * tin)
    rng = np.random.default_rng(seed)
    noise = (rng.standard_normal(s.size) + 1j * rng.standard_normal(s.size)) * 0.05
    return (s + noise).astype(np.complex64)


@pytest.mark.parametrize("delay_ms,start_ms", [(1.2, 0.0), (1.2, 317.0), (40.0, 905.5)])
def test_a_known_delay_comes_back_on_the_utc_second(delay_ms, start_ms):
    second = datetime(2026, 11, 12, 12, 0, 7, tzinfo=timezone.utc)
    cpi_start = second.timestamp() + start_ms / 1000
    # The radar's sweep phase at our first sample = start_ms; tdma 0 means the
    # replica assumes phase 0, so the peak lands at (delay - start) mod period.
    rx = _signal(delay_ms / 1000, start_into_sweep_s=start_ms / 1000)
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA,
                  sweep_repetition_hz=SRF)
    cap, arrs = sdb.rows_for_cpi(
        result=res, cpi_start_utc=datetime.fromtimestamp(cpi_start, tz=timezone.utc),
        tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=1.0 / SRF,
        reporter_id="", t_level="T6", expected=["BLCK"], detector_version="codar-sounder/test",
        duration_s=8.0)
    assert arrs, "no arrival found"
    best = max(arrs, key=lambda a: a["level_db"])
    assert abs(best["delay_ns"] - delay_ms * 1e6) < 25_000          # one range bin ~ 15.6 us
    assert best["group_key"] == sr.group_key(4_463_000.0, KAPPA)
    assert best["origin"] == "t6_anchor"
    assert best["freq_hz"] == 4_463_000.0
    assert tuple(best) == sr.ARRIVAL_COLUMNS and tuple(cap) == sr.CAPTURE_COLUMNS
    assert cap["n_found"] == len(arrs) and cap["expected"] == {"BLCK": 1.0}


def test_the_tdma_offset_shifts_the_replica_not_the_answer():
    second = datetime(2026, 11, 12, 12, 0, 7, tzinfo=timezone.utc)
    rx = _signal(0.0012, start_into_sweep_s=0.2)
    out = []
    for tdma in (0, 6400):
        res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA,
                      sweep_repetition_hz=SRF, phase_offset_samples=tdma)
        _, arrs = sdb.rows_for_cpi(
            result=res, cpi_start_utc=datetime.fromtimestamp(second.timestamp() + 0.2,
                                                             tz=timezone.utc),
            tdma_offset_samples=tdma, centre_hz=4_463_000.0, period_s=1.0,
            reporter_id="", t_level="T3", expected=[], detector_version="t", duration_s=8.0)
        out.append(max(arrs, key=lambda a: a["level_db"])["delay_ns"])
    assert abs(out[0] - out[1]) < 25_000
    assert abs(out[0] - 1_200_000) < 25_000


def test_noise_alone_finds_nothing():
    rng = np.random.default_rng(3)
    rx = ((rng.standard_normal(8 * N) + 1j * rng.standard_normal(8 * N)) * 0.05).astype(np.complex64)
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA, sweep_repetition_hz=SRF)
    cap, arrs = sdb.rows_for_cpi(
        result=res, cpi_start_utc=datetime(2026, 11, 12, tzinfo=timezone.utc),
        tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=1.0, reporter_id="",
        t_level=None, expected=[], detector_version="t", duration_s=8.0)
    assert arrs == [] and cap["n_found"] == 0 and cap["origin"] == ""


def test_only_the_first_transmitter_of_each_sweep_group_writes_rows(tmp_path):
    """Transmitters sharing a group differ only by TDMA offset and see the
    same arrivals; a second writer would double every arrival in sigmondb."""
    from codar_sounder.core import daemon as daemon_mod

    class FakeEmitter:
        active = True
        def __init__(self):
            self.calls = []
        def emit(self, **kw):
            self.calls.append(kw)
        def close(self):
            pass

    def tx(i, rate=-25733.913, tdma=0):
        return {"id": i, "center_freq_hz": 4_537_180, "sweep_rate_hz_per_s": rate,
                "sweep_bw_hz": 25734, "sweep_repetition_hz": 1.0, "tx_lat_deg": 36.18,
                "tx_lon_deg": -75.75, "tdma_offset_samples": tdma}

    block = {"status": "kfs-status.local", "channel_name": "codar-4537khz",
             "transmitter": [tx("DUCK"), tx("HATY", tdma=32000), tx("OSU", rate=-47791.553)]}
    config = {"station": {"callsign": "KFS", "receiver_lat": 37.39, "receiver_lon": -122.41},
              "paths": {"output_dir": str(tmp_path)},
              "processing": {"coherent_seconds": 1, "sample_rate_hz": 64000,
                             "force_synthetic": True},
              "radiod": [block]}
    em = FakeEmitter()
    d = daemon_mod.SounderDaemon(config, block, sink_writer=None, sigmondb_emitter=em)
    hooks = {p.station_id: p.sigmondb_hook for p in d.pipelines}
    assert hooks["DUCK"] is not None and hooks["OSU"] is not None
    assert hooks["HATY"] is None
    hooks["DUCK"]("result", "start")
    assert em.calls[0]["expected"] == ["DUCK", "HATY"]
    assert em.calls[0]["centre_hz"] == 4_537_180.0 and em.calls[0]["period_s"] == 1.0


def _rows(tmp_path=None, delay_ms=1.2, srf=SRF, store=None):
    rx = _signal(delay_ms / 1000, n_sweeps=32)   # scintillation wants >= its minimum
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA, sweep_repetition_hz=srf)
    return sdb.rows_for_cpi(
        result=res, cpi_start_utc=datetime(2026, 11, 12, 12, 0, 7, tzinfo=timezone.utc),
        tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=1.0 / srf,
        reporter_id="", t_level="T6", expected=[], detector_version="t", duration_s=32.0,
        phase_store=store)


def test_arrivals_carry_scintillation_phase_and_the_sweep_rate():
    cap, arrs = _rows()
    best = max(arrs, key=lambda a: a["level_db"])
    assert best["s4"] is not None and best["sigma_phi_rad"] is not None
    assert best["carrier_phase_rad"] is not None and -np.pi <= best["carrier_phase_rad"] <= np.pi
    assert best["engineering"]["sweep_repetition_hz"] == "1"
    assert best["engineering"]["phase_coherent"] == "1"       # a clean synthetic chirp
    assert cap["engineering"]["sweep_repetition_hz"] == "1"


def test_phase_series_stay_on_the_station_and_the_capture_points_at_them(tmp_path):
    import json
    store = sdb.PhaseStore(tmp_path, keep_days=7)
    cap, arrs = _rows(store=store)
    files = list(tmp_path.rglob("*.jsonl"))
    assert len(files) == 1 and cap["ring_ref"] == str(files[0].relative_to(tmp_path))
    rec = [json.loads(l) for l in files[0].read_text().splitlines()]
    assert len(rec) == len(arrs)
    assert len(rec[0]["phase_rad"]) == 32 and len(rec[0]["amp_db"]) == 32  # one per sweep
    assert rec[0]["delay_ns"] in {a["delay_ns"] for a in arrs}


def test_the_phase_store_prunes_days_past_its_keep(tmp_path):
    store = sdb.PhaseStore(tmp_path, radiod="r", keep_days=2)
    old = tmp_path / "r" / "phase" / "g" / "2026-11-01.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text("{}\n")
    store.prune(today=datetime(2026, 11, 12, tzinfo=timezone.utc).date())
    assert not old.exists()


def _daemon_with_fake_emitter(tmp_path):
    from codar_sounder.core import daemon as daemon_mod

    class FakeEmitter:
        active = True
        def __init__(self):
            self.calls = []
        def emit(self, **kw):
            self.calls.append(kw)
        def close(self):
            pass

    tx = {"id": "DUCK", "center_freq_hz": 4_537_180, "sweep_rate_hz_per_s": -25733.913,
          "sweep_bw_hz": 25734, "sweep_repetition_hz": 1.0, "tx_lat_deg": 36.18,
          "tx_lon_deg": -75.75, "tdma_offset_samples": 0}
    block = {"status": "kfs-status.local", "channel_name": "codar-4537khz",
             "transmitter": [tx]}
    config = {"station": {"callsign": "KFS", "receiver_lat": 37.39, "receiver_lon": -122.41},
              "paths": {"output_dir": str(tmp_path)},
              "processing": {"coherent_seconds": 1, "sample_rate_hz": 64000,
                             "force_synthetic": True},
              "radiod": [block]}
    em = FakeEmitter()
    return daemon_mod.SounderDaemon(config, block, sink_writer=None,
                                    sigmondb_emitter=em, supervised=True), em


def test_the_hook_emits_the_anchor_of_its_own_cpi_not_the_sources_latest(tmp_path):
    """Each CPI's rows ride the anchor that labelled that CPI (AC0G-ND,
    2026-11-19), never whatever the source holds by the time rows emit."""
    d, em = _daemon_with_fake_emitter(tmp_path)
    from types import SimpleNamespace
    d.iq_source = SimpleNamespace(anchor="the source's newer anchor")
    d.pipelines[0].sigmondb_hook("result", "start", "this CPI's anchor")
    assert em.calls[0]["anchor"] == "this CPI's anchor"


def test_the_run_loop_carries_each_yielded_anchor_to_its_cpi(tmp_path, monkeypatch):
    from codar_sounder.core import daemon as daemon_mod
    d, _ = _daemon_with_fake_emitter(tmp_path)
    t0 = datetime(2026, 11, 19, 19, 11, tzinfo=timezone.utc)
    d.iq_source = [(np.zeros(4, np.complex64), t0, "A0"),
                   (np.zeros(4, np.complex64), t0, "A1")]
    seen = []
    monkeypatch.setattr(daemon_mod._TransmitterPipeline, "process_cpi",
                        lambda self, rx, utc, anchor=None: seen.append(anchor))
    d.run()
    assert seen == ["A0", "A1"]


def test_a_source_yielding_pairs_still_runs(tmp_path, monkeypatch):
    """The synthetic source yields (samples, utc); its CPIs carry no anchor."""
    from codar_sounder.core import daemon as daemon_mod
    d, _ = _daemon_with_fake_emitter(tmp_path)
    t0 = datetime(2026, 11, 19, 19, 11, tzinfo=timezone.utc)
    d.iq_source = [(np.zeros(4, np.complex64), t0)]
    seen = []
    monkeypatch.setattr(daemon_mod._TransmitterPipeline, "process_cpi",
                        lambda self, rx, utc, anchor=None: seen.append(anchor))
    d.run()
    assert seen == [None]


# --- arrival rows kept beside the sink: the upload deletes them -------------

class _Sink:
    def __init__(self):
        self.rows = []
    def insert(self, rows):
        self.rows.extend(rows)
    def close(self):
        pass


def _emit(em, srf=SRF, year=2026):
    rx = _signal(1.2 / 1000, n_sweeps=32)
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA, sweep_repetition_hz=srf)
    return em.emit(result=res,
                   cpi_start_utc=datetime(year, 11, 12, 12, 0, 7, tzinfo=timezone.utc),
                   tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=1.0 / srf,
                   expected=[], duration_s=32.0, anchor=None)


def test_an_arrival_lands_in_the_sink_and_the_daily_jsonl_with_the_same_keys(tmp_path,
                                                                            monkeypatch):
    import json
    # The 30-day prune counts from the host's date: hold it at the row's
    # date, so the file is not pruned once the real calendar moves on.
    _host_date(monkeypatch, 2026, 11, 12)
    arrival, capture = _Sink(), _Sink()
    em = sdb.Emitter((arrival, capture), reporter_id="", detector_version="t",
                     state_dir=tmp_path)
    n = _emit(em)
    path = tmp_path / "arrivals" / "arrivals-20261112.jsonl"
    lines = [json.loads(l) for l in path.read_text().splitlines()]
    assert n >= 1 and len(lines) == len(arrival.rows) == n
    assert [list(r) for r in lines] == [list(r) for r in arrival.rows]
    assert list(lines[0]) == list(sr.ARRIVAL_COLUMNS)
    assert lines == json.loads(json.dumps(arrival.rows))


def test_a_jsonl_write_error_leaves_the_sink_insert_intact(tmp_path):
    arrival, capture = _Sink(), _Sink()
    (tmp_path / "arrivals").write_text("a file where the directory belongs")
    em = sdb.Emitter((arrival, capture), reporter_id="", detector_version="t",
                     state_dir=tmp_path)
    n = _emit(em)
    assert n >= 1 and len(arrival.rows) == n and len(capture.rows) == 1


def _host_date(monkeypatch, y, m, d):
    from datetime import date
    monkeypatch.setattr(sdb, "_host_today", lambda: date(y, m, d), raising=False)


def test_the_arrival_files_prune_at_30_days_once_a_day(tmp_path, monkeypatch):
    _host_date(monkeypatch, 2026, 11, 12)
    d = tmp_path / "arrivals"
    d.mkdir()
    old, keep = d / "arrivals-20261012.jsonl", d / "arrivals-20261014.jsonl"  # 31 d, 29 d
    old.write_text("{}\n")
    keep.write_text("{}\n")
    em = sdb.Emitter((_Sink(), _Sink()), reporter_id="", detector_version="t",
                     state_dir=tmp_path)
    _emit(em)
    assert not old.exists() and keep.exists()
    old.write_text("{}\n")                       # a second emit the same day does not rescan
    _emit(em)
    assert old.exists()


def test_a_row_dated_a_year_ahead_deletes_nothing(tmp_path, monkeypatch):
    """Pruning counts from the host's UTC date, not from a row's label."""
    _host_date(monkeypatch, 2026, 11, 12)
    d = tmp_path / "arrivals"
    d.mkdir()
    files = [d / f"arrivals-{s}.jsonl" for s in ("20261012", "20261014", "20261110")]
    for f in files:
        f.write_text("{}\n")
    em = sdb.Emitter((_Sink(), _Sink()), reporter_id="", detector_version="t",
                     state_dir=tmp_path)
    _emit(em, year=2027)
    assert all(f.exists() for f in files[1:])      # within 30 d of the host date: kept
    assert not files[0].exists()                   # 31 d old by the host's date: housekeeping
    assert (d / "arrivals-20271112.jsonl").exists()


# --- the half sweep (ledger codar-sounder-half-sweep-delay) -----------------
# The replica sweeps f = k t from the channel centre; a CODAR sweep crosses
# the centre half a sweep after it starts.  delay_ns counts from the sweep
# start (sigmondb schema; wd30 publish.py; hamsci-dsp gated()), so a chirp at
# a known delay must come back there, within one range bin, 1 / (P |k|).

def _band_chirp(kappa, period_s, sweep_s, tau_s, *, gate_period_s=None, n_periods=8,
                start_into_sweep_s=0.0):
    """A chirp that sweeps the band around the centre in sweep_s, starting
    tau_s after the UTC second (silent for the rest of a longer period); an
    optional 50 % on/off gate, phase 0 at the sweep start."""
    n = int(round(period_s * FS))
    t = np.arange(n_periods * n) / FS + start_into_sweep_s - tau_s
    u = np.mod(t, period_s)
    s = np.exp(1j * np.pi * kappa * (u - sweep_s / 2) ** 2) * (u < sweep_s)
    if gate_period_s is not None:
        s = s * (np.mod(u / gate_period_s, 1.0) < 0.5)
    return s.astype(np.complex64)


def _fold_err_ns(got_ns, want_ns, period_s):
    p = round(period_s * 1e9)
    return abs((got_ns - want_ns + p // 2) % p - p // 2)


SHAPES = {   # name: (period_s, sweep_s or None, gate_period_s or None)
    "continuous": (1.0, None, None),
    "continuous-gated-on-off": (1.0, None, 1945.6e-6),
    "gated-sweep-0.5s": (1.0, 0.5, None),
    "continuous-0.5s-period": (0.5, None, None),
}


@pytest.mark.parametrize("kappa", [KAPPA, -KAPPA], ids=["down", "up"])
@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize("tau_s", [0.0429, 0.3, 0.7])
def test_a_chirp_at_a_known_delay_comes_back_from_the_sweep_start(shape, kappa, tau_s):
    period, sweep, gate = SHAPES[shape]
    tau_s = tau_s % period
    rx = _band_chirp(kappa, period, sweep or period, tau_s, gate_period_s=gate)
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=kappa,
                  sweep_repetition_hz=1.0 / period)
    _, arrs = sdb.rows_for_cpi(
        result=res, cpi_start_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
        tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=period, sweep_s=sweep,
        reporter_id="X", t_level="T6", expected=[], detector_version="t", duration_s=8.0)
    best = max(arrs, key=lambda a: a["level_db"])
    bin_ns = 1e9 / (period * abs(kappa))                  # 38.9 us at 1 s, 4.463 MHz
    assert _fold_err_ns(best["delay_ns"], round(tau_s * 1e9), period) <= bin_ns
    assert best["group_key"] == sr.group_key(4_463_000.0, kappa, period, sweep)


def test_the_tdma_offset_still_shifts_only_the_replica_after_the_half_sweep():
    """A TDMA offset from tdma-scan carries the half sweep (its zero-offset
    replica peaks at the centre crossing); rows_for_cpi must land on the sweep
    start with or without one."""
    out = []
    for tdma in (0, 6400, 32000):
        rx = _band_chirp(KAPPA, 1.0, 1.0, 0.0012, start_into_sweep_s=0.2)
        res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA,
                      sweep_repetition_hz=1.0, phase_offset_samples=tdma)
        _, arrs = sdb.rows_for_cpi(
            result=res, cpi_start_utc=datetime(2026, 11, 12, 12, 0, 7, 200000,
                                               tzinfo=timezone.utc),
            tdma_offset_samples=tdma, centre_hz=4_463_000.0, period_s=1.0,
            reporter_id="", t_level="T6", expected=[], detector_version="t", duration_s=8.0)
        out.append(max(arrs, key=lambda a: a["level_db"])["delay_ns"])
    assert all(_fold_err_ns(d, 1_200_000, 1.0) <= 38_900 for d in out)


def test_the_phase_store_counts_from_the_sweep_start(tmp_path):
    """sweep_start_ns names the radar's sweep start, tau_ns the path delay
    (as codar.spots reads it), and their sum folds to the row's delay_ns."""
    import json
    store = sdb.PhaseStore(tmp_path, keep_days=7)
    rx = _band_chirp(KAPPA, 1.0, 1.0, 0.0429, n_periods=32)
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA, sweep_repetition_hz=1.0)
    _, arrs = sdb.rows_for_cpi(
        result=res, cpi_start_utc=datetime(2026, 11, 12, 12, 0, 7, tzinfo=timezone.utc),
        tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=1.0, reporter_id="",
        t_level="T6", expected=[], detector_version="t", duration_s=32.0, phase_store=store)
    (path,) = list(tmp_path.rglob("*.jsonl"))
    rec = [json.loads(l) for l in path.read_text().splitlines()]
    top = max(rec, key=lambda r: r["level_db"])
    assert (top["sweep_start_ns"] + top["tau_ns"]) % 10**9 == top["delay_ns"]
    assert _fold_err_ns(top["delay_ns"], 42_900_000, 1.0) <= 38_900
    second = datetime(2026, 11, 12, 12, 0, 7, tzinfo=timezone.utc).timestamp()
    assert top["sweep_start_ns"] == round(second * 1e9) - 500_000_000


def test_the_emitter_passes_the_sweep_duration_through(tmp_path):
    arrival, capture = _Sink(), _Sink()
    em = sdb.Emitter((arrival, capture), reporter_id="", detector_version="t")
    rx = _band_chirp(KAPPA, 1.0, 0.5, 0.3)
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA, sweep_repetition_hz=1.0)
    n = em.emit(result=res, cpi_start_utc=datetime(2026, 11, 12, tzinfo=timezone.utc),
                tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=1.0, sweep_s=0.5,
                expected=[], duration_s=8.0, anchor=None)
    assert n >= 1
    best = max(arrival.rows, key=lambda a: a["level_db"])
    assert _fold_err_ns(best["delay_ns"], 300_000_000, 1.0) <= 38_900
    assert best["group_key"].endswith("sweep0.5s")


# --- an A0 coast: named as a coast, with its U --------------------------------
# hamsci-dsp 0.19.0: an A0 station that lost its last time source keeps the
# offset it held; hf-timestd publishes no tier, clock_state "holdover", the
# coast's time_method, a growing U (k = 2) and a coast block.  The rows name
# the coast; the server-facing provenance block stays null, as for any
# non-T6 row, so wd30's solver never counts a coast row for offsets.

COAST_METHOD = "hamsci:internal-oscillator-coast"


def _coast_snap(*, method=COAST_METHOD, clock_state="holdover", coast=True,
                u_ns=14_400_000):
    from hamsci_dsp.timing import AuthoritySnapshot, STANDARD_TIMING_KEYS
    std = dict.fromkeys(STANDARD_TIMING_KEYS)
    std.update(time_uncertainty_ns=u_ns, time_coverage_factor=2,
               time_source="INTERNAL_OSCILLATOR", clock_state=clock_state,
               time_method=method)
    return AuthoritySnapshot(
        utc_published=datetime(2026, 11, 12, 12, 0, 0, tzinfo=timezone.utc),
        a_level="A0", t_level_active=None, t_level_available=[],
        t_level_witnesses=[], rtp_to_utc_offset_ns=2_000_000, sigma_ns=None,
        stations_contributing=[], last_transition_utc=None,
        disagreement_flags=[], standard=std,
        coast=({"from_tier": "T3", "since_utc": "2026-11-12T11:00:00Z",
                "elapsed_s": 3600.0, "rate_ppm": 2.0, "rate_source": "unmeasured"}
               if coast else None))


def _anchor(snap, rtp_referenced=True):
    from types import SimpleNamespace
    return SimpleNamespace(snapshot=snap, rtp_referenced=rtp_referenced)


def test_a_coast_anchor_names_the_coast():
    assert sdb.anchor_t_level(_anchor(_coast_snap())) == "coast"


@pytest.mark.parametrize("kw", [dict(method="hamsci:none"),
                                dict(clock_state="free-running"),
                                dict(coast=False)])
def test_a_tierless_snapshot_missing_a_coast_marker_names_nothing(kw):
    assert sdb.anchor_t_level(_anchor(_coast_snap(**kw))) is None


def test_a_coast_anchor_not_rtp_referenced_names_nothing():
    assert sdb.anchor_t_level(_anchor(_coast_snap(), rtp_referenced=False)) is None


def test_coast_rows_name_the_coast_and_carry_its_u_beside_a_null_server_block(tmp_path):
    arrival, capture = _Sink(), _Sink()
    em = sdb.Emitter((arrival, capture), reporter_id="", detector_version="t")
    rx = _signal(1.2 / 1000, n_sweeps=32)
    res = dechirp(rx, sample_rate_hz=FS, sweep_rate_hz_per_s=KAPPA, sweep_repetition_hz=SRF)
    n = em.emit(result=res, cpi_start_utc=datetime(2026, 11, 12, 12, 0, 7, tzinfo=timezone.utc),
                tdma_offset_samples=0, centre_hz=4_463_000.0, period_s=1.0,
                expected=[], duration_s=32.0, anchor=_anchor(_coast_snap()))
    assert n >= 1
    for row in arrival.rows + capture.rows:
        eng = row["engineering"]
        assert eng["t_level"] == "coast"
        assert eng["clock_state"] == "holdover"
        assert eng["time_method"] == COAST_METHOD
        assert eng["time_uncertainty_ns"] == "14400000"
        assert eng["time_coverage_factor"] == "2"
        # wd30 counts a row for offsets only by origin/u_epoch_ns: unchanged.
        assert (row["u_epoch_ns"], row["origin"], row["a_level_provenance"]) == (None, "", "")


def test_tier_rows_gain_no_coast_keys(tmp_path):
    arrival, capture = _Sink(), _Sink()
    em = sdb.Emitter((arrival, capture), reporter_id="", detector_version="t")
    _emit(em)
    for row in arrival.rows + capture.rows:
        assert "clock_state" not in row["engineering"]
        assert "time_uncertainty_ns" not in row["engineering"]
