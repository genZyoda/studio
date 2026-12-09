import json

import pytest

from studio import estimate as E


def test_every_number_says_where_it_came_from():
    figures = E.all_figures()
    assert len(figures) > 30
    for fig in figures:
        assert fig.basis in {"measured", "published", "estimated"}
        assert fig.source


def test_the_default_lipsync_path_needs_no_gpu_and_is_fast_on_the_mac():
    lip = E.mac(24.9, "lipsync", program_minutes=19.55)
    face = E.mac(24.9, "face-copy", program_minutes=19.55)
    assert lip.usd == face.usd == 0
    assert lip.seconds < 30 * 60  # minutes, not hours
    assert 2.5 * 3600 < face.seconds < 3.5 * 3600  # ~2.7 h of LivePortrait, as measured
    hosted = E.hosted(25, E.cpu_by_key("cf-containers"))
    assert hosted.usd < 0.50  # cents, on CPU alone


def test_cost_grows_with_length_and_the_start_is_paid_once():
    cpu = E.cpu_by_key("cf-containers")
    one, ten = E.hosted(1, cpu), E.hosted(10, cpu)
    assert one.usd < ten.usd < 10 * one.usd
    gpu = E.gpu_by_key("modal-l4")
    assert E.gpu_facecopy(1, gpu).usd < E.gpu_facecopy(10, gpu).usd < 10 * E.gpu_facecopy(1, gpu).usd


def test_face_copy_follows_the_cut_and_coverage_and_costs_more_than_lipsync():
    gpu = E.gpu_by_key("modal-l4")
    start = gpu.cold_start_s.value + E.MODEL_LOAD_S.value
    full = E.gpu_facecopy(25, gpu, program_minutes=20).seconds - start
    assert full == pytest.approx(20 * 60 * 15 / 11)
    half = E.gpu_facecopy(25, gpu, coverage=0.5, program_minutes=20).seconds - start
    assert half == pytest.approx(full / 2)
    with pytest.raises(ValueError):
        E.gpu_facecopy(25, gpu, coverage=1.5)
    cpu = E.cpu_by_key("modal-cpu")
    assert E.hosted(25, cpu, "face-copy", gpu).usd > E.hosted(25, cpu).usd
    with pytest.raises(ValueError, match="GPU"):
        E.hosted(25, cpu, "face-copy")


def test_hourly_machines_bill_their_minimum():
    vm = E.cpu_by_key("hetzner-ccx33")
    assert E.hosted(0.1, vm).usd > vm.min_billed_s * vm.usd_per_s.value
    gpu = E.gpu_by_key("aws-g6")
    assert E.gpu_facecopy(0, gpu).usd >= gpu.min_billed_s * gpu.usd_per_s.value


def test_price_floor_covers_cost_margin_and_card_fees():
    for minutes in (1, 25, 60, 180):
        for cpu in E.CPU_OFFERS:
            for gpu in (None, *E.GPU_OFFERS):
                c = E.hosted(minutes, cpu, "face-copy" if gpu else "lipsync", gpu)
                net = (
                    c.floor * (1 - E.CARD_FEE_PCT.value)
                    - E.CARD_FEE_FIXED_USD.value / E.VIDEOS_PER_CHARGE.value
                )
                assert net + 1e-9 >= c.usd * E.TARGET_MARGIN.value
                assert c.floor >= E.MIN_PRICE_USD


def test_unknown_option_names_the_known_ones():
    with pytest.raises(KeyError, match="cf-containers"):
        E.cpu_by_key("nope")
    with pytest.raises(KeyError, match="modal-l4"):
        E.gpu_by_key("nope")


def test_report_reads_a_work_folder_without_running_anything(tmp_path):
    work = tmp_path / "work"
    (work / "cut").mkdir(parents=True)
    camera = tmp_path / "camera.mp4"
    camera.write_bytes(b"\0" * 2_000_000)
    (work / "source.json").write_text(json.dumps({"duration": 1500.0, "camera": str(camera), "screen": None}))
    (work / "cut" / "timeline.json").write_text(json.dumps({"duration": 1200.0, "items": []}))
    text = E.report(work, coverage=0.5)
    assert "Recording: 25.0 min (measured cut: 20.0 min), mascot on screen 50% of the cut, 0.0 GB" in text
    assert "lip-sync mascot (default)" in text
    for offer in (*E.CPU_OFFERS, *E.GPU_OFFERS):
        assert offer.label in text
    assert "nothing was contacted" in text


def test_the_public_prices_in_the_doc_clear_every_option():
    """docs/cloud.md: lip-sync $1 up to 30 min then $0.05/min; face-copy $0.15/min, $2 minimum."""
    for minutes in range(1, 181):
        lipsync_price = 1.0 if minutes <= 30 else 1.0 + 0.05 * (minutes - 30)
        facecopy_price = max(2.0, 0.15 * minutes)
        for cpu in E.CPU_OFFERS:
            assert lipsync_price + 1e-9 >= E.hosted(minutes, cpu).floor
            for gpu in E.GPU_OFFERS:
                assert facecopy_price + 1e-9 >= E.hosted(minutes, cpu, "face-copy", gpu).floor
