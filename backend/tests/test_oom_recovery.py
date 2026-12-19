"""Regression tests for ONNX Runtime allocation-failure recovery.

ONNX Runtime raises a plain RuntimeException (not MemoryError) when its BFC
arena cannot grow, e.g.

    [ONNXRuntimeError] : 1 : FAIL : ... bfc_arena.cc:360
    onnxruntime::BFCArena::AllocateRawInternal Failed to allocate memory for
    requested buffer of size 134217728

Before the fix this escaped every retry path and was shown to the user verbatim.
"""
from pathlib import Path
import sys

from PIL import Image
import pytest

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import rembg

from app.services.bg_jobs import _user_facing_error
from bg_engines import models
from bg_engines.common import available_ram_gb

ONNX_ARENA_ERROR = (
    "[ONNXRuntimeError] : 1 : FAIL : Non-zero status code returned while running "
    "Concat node. Name:'/Concat_9' Status Message: "
    "N:\\_work\\1\\s\\onnxruntime\\core\\framework\\bfc_arena.cc:360 "
    "onnxruntime::BFCArena::AllocateRawInternal Failed to allocate memory for "
    "requested buffer of size 134217728"
)


@pytest.fixture
def fake_models(monkeypatch):
    """Stub out ONNX sessions; record every (model, side) attempt."""
    attempts: list[tuple[str, int]] = []
    monkeypatch.setattr(models, "_session", lambda name, no_arena=False: name)
    monkeypatch.setattr(models, "free", lambda keep_primary=True: None)

    def install(fail_at_or_above: int = 10 ** 9, fail_models: tuple[str, ...] = ()):
        """Fail on an input side, on named models, or both.

        `fail_models` is the realistic knob: a model is too heavy or it is not,
        and the input side does not change that, because every rembg session
        normalises to its own fixed input before inference.
        """
        def fake_remove(work, session=None, only_mask=False, post_process_mask=False):
            side = max(work.size)
            attempts.append((session, side))
            if side >= fail_at_or_above or session in fail_models:
                raise RuntimeError(ONNX_ARENA_ERROR)
            return Image.new("L", work.size, 200)

        monkeypatch.setattr(rembg, "remove", fake_remove)

    return attempts, install


def test_arena_error_is_classified_as_allocation_failure():
    assert models.is_allocation_failure(RuntimeError(ONNX_ARENA_ERROR))
    assert models.is_allocation_failure(MemoryError())


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Background removal was cancelled."),
        ValueError("unknown tier"),
        OSError("cannot identify image file"),
    ],
)
def test_unrelated_errors_are_not_allocation_failures(exc):
    assert not models.is_allocation_failure(exc)


def test_retry_plan_steps_down_models_not_resolution():
    """Retries drop to a lighter model; they never re-run the same one smaller.

    rembg normalises to each model's fixed input (u2net 320x320,
    birefnet-general 1024x1024) and resizes the mask back, so `max_side` never
    reaches the graph. Measured peak commit varied ~10 MB across 512/768/1024,
    on a 1400 MB total - retrying smaller only costs another failed load.
    """
    plan = models._retry_plan("birefnet-general", 1280)
    assert all(model != "birefnet-general" for model, _ in plan)
    names = [model for model, _ in plan]
    assert names == ["birefnet-general-lite", "isnet-general-use", "u2net", "u2netp"]
    # Monotonically lighter, ending at the one model that always fits.
    assert names[-1] == "u2netp"

    # Every heavy model must reach u2netp; a missing link is a dead end that
    # loads a 977 MB file on a 0.6 GB machine.
    for heavy in ("bria-rmbg", "birefnet-portrait", "birefnet-general-fp16"):
        assert [m for m, _ in models._retry_plan(heavy, 1024)][-1] == "u2netp", heavy
    # u2netp itself is the floor: nothing lighter to try.
    assert models._retry_plan("u2netp", 960) == []


def test_recovers_with_a_lighter_model(fake_models):
    """The heavy model cannot allocate; the next one down produces the mask."""
    attempts, install = fake_models
    install(fail_models=("birefnet-general", "birefnet-general-lite"))

    img = Image.new("RGB", (2000, 1500), (120, 90, 60))
    mask, used = models.segment_with_model(img, "birefnet-general", 1280)

    assert [model for model, _ in attempts] == [
        "birefnet-general",
        "birefnet-general-lite",
        "isnet-general-use",
    ]
    assert used == "isnet-general-use"
    # No attempt repeats a model at a smaller side - that cannot save memory.
    assert len(attempts) == len({model for model, _ in attempts})
    # Mask is returned at the caller's full resolution whichever model ran.
    assert mask.shape == (1500, 2000)
    assert mask.dtype.name == "float32"


def test_exhausted_retries_raise_memory_error_without_onnx_internals(fake_models):
    attempts, install = fake_models
    install(fail_at_or_above=0)  # nothing can allocate

    img = Image.new("RGB", (800, 600), (10, 20, 30))
    with pytest.raises(MemoryError) as excinfo:
        models.segment_with_model(img, "birefnet-general", 1280)

    message = str(excinfo.value)
    assert "ONNXRuntimeError" not in message
    assert "bfc_arena" not in message
    assert len(attempts) > 1
    # MemoryError is what the tier-fallback loop in process_background_removal
    # catches, so exhaustion degrades the tier instead of failing the request.


def test_non_memory_errors_are_not_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(models, "_session", lambda name, no_arena=False: name)
    monkeypatch.setattr(models, "free", lambda keep_primary=True: None)

    def boom(work, session=None, only_mask=False, post_process_mask=False):
        calls.append(1)
        raise ValueError("corrupt model file")

    monkeypatch.setattr(rembg, "remove", boom)

    with pytest.raises(ValueError):
        models.segment_with_model(Image.new("RGB", (64, 64)), "birefnet-general", 1280)
    assert len(calls) == 1


def test_job_error_message_is_actionable_and_hides_internals():
    message = _user_facing_error(RuntimeError(ONNX_ARENA_ERROR))
    assert "ONNXRuntimeError" not in message
    assert "bfc_arena" not in message
    assert "Concat" not in message
    assert "memory" in message.lower()


# --------------------------------------------------------------------------
# Model-load failures. ONNX spells this one "bad allocation" (a space, not an
# underscore) and raises it from InferenceSession construction, so it needs a
# different retry strategy than an inference-time arena failure.
# --------------------------------------------------------------------------

ONNX_LOAD_ERROR = (
    "[ONNXRuntimeError] : 1 : FAIL : Load model from "
    "C:\\Users\\x\\.rembg\\models\\birefnet-general\\birefnet-general.onnx "
    "failed:bad allocation"
)


def test_bad_allocation_on_model_load_is_an_allocation_failure():
    assert models.is_allocation_failure(RuntimeError(ONNX_LOAD_ERROR))


def test_model_load_failure_is_detected():
    assert models.is_model_load_failure(RuntimeError(ONNX_LOAD_ERROR))
    # An arena failure during inference is NOT a load failure.
    assert not models.is_model_load_failure(RuntimeError(ONNX_ARENA_ERROR))


def test_load_failure_skips_pointless_resolution_retries():
    """A 928 MB model that will not load does not load at a smaller input size."""
    load_plan = models._retry_plan("birefnet-general", 1280, load_failed=True)
    assert all(model != "birefnet-general" for model, _ in load_plan)
    # Steps through the mid-weight model rather than collapsing to the weakest.
    assert load_plan[0][0] == "birefnet-general-lite"
    assert [m for m, _ in load_plan].index("u2netp") > [
        m for m, _ in load_plan
    ].index("isnet-general-use")

    # An inference-time arena failure gets the same plan: resolution is not the
    # lever for either, so the two no longer diverge.
    infer_plan = models._retry_plan("birefnet-general", 1280, load_failed=False)
    assert infer_plan == load_plan


def test_recovers_from_a_model_load_failure(fake_models):
    """birefnet cannot load; a lighter model must still produce a mask."""
    attempts, _ = fake_models

    def fake_remove(work, session=None, only_mask=False, post_process_mask=False):
        attempts.append((session, max(work.size)))
        if session == "birefnet-general":
            raise RuntimeError(ONNX_LOAD_ERROR)
        return Image.new("L", work.size, 180)

    import rembg as _rembg

    _rembg.remove = fake_remove
    mask, used = models.segment_with_model(
        Image.new("RGB", (1600, 1200)), "birefnet-general", 1280
    )
    assert used == "birefnet-general-lite"
    assert mask.shape == (1200, 1600)
    # Exactly one wasted birefnet attempt, not one per resolution step.
    assert sum(1 for m, _ in attempts if m == "birefnet-general") == 1


# --------------------------------------------------------------------------
# available_ram_gb drives every RAM guard. On Windows/macOS it used to return a
# hardcoded 8.0, making min_ram_gb gates no-ops on a developer machine.
# --------------------------------------------------------------------------


def test_available_ram_is_measured_not_assumed(monkeypatch):
    """Without the pin from conftest, the value must come from the OS."""
    monkeypatch.delenv("ZENVYRA_AVAILABLE_RAM_GB", raising=False)
    value = available_ram_gb()
    assert isinstance(value, float)
    assert value >= 0.0
    # The old implementation returned exactly 8.0 on any non-Linux host.
    # A measured value landing on 8.0 to the bit is implausible.
    assert value != 8.0, "available_ram_gb() is still returning the hardcoded default"


def test_ram_override_pins_the_value(monkeypatch):
    monkeypatch.setenv("ZENVYRA_AVAILABLE_RAM_GB", "0.4")
    assert available_ram_gb() == pytest.approx(0.4)
    # A malformed override falls back to real detection rather than crashing.
    monkeypatch.setenv("ZENVYRA_AVAILABLE_RAM_GB", "not-a-number")
    assert available_ram_gb() >= 0.0


def test_low_ram_degrades_stage_instead_of_failing(monkeypatch):
    """The Studio stage must step down, not raise, when RAM cannot hold BiRefNet."""
    import io

    from PIL import Image as _Image

    from bg_engines import process_background_removal

    monkeypatch.setenv("ZENVYRA_AVAILABLE_RAM_GB", "0.3")
    buf = io.BytesIO()
    _Image.new("RGB", (96, 72), (180, 140, 90)).save(buf, format="PNG")

    result = process_background_removal(buf.getvalue(), tier="pro")
    assert result.tier_used != "pro"
    assert result.image_bytes
    # The warning must name the stage the USER picked, in the words the UI
    # shows ("Studio"), not an internal tier id or an intermediate stage.
    warning = result.quality_warning or ""
    assert "Studio" in warning, warning
    assert "pro" not in warning.split(), warning
    assert "free memory" in warning or "ran out of memory" in warning, warning


# --------------------------------------------------------------------------
# Hard (cgroup) vs soft (pagefile) memory limits.
#
# Gating every host as if it were a container is what pinned a 5.8 GB laptop
# with 0.6 GB free to u2netp (4.4 MB) and the Proof pipeline, which is the
# "not a real background remover" failure. Gating every host as if it had swap
# would get a 512 MB container OOM-killed. The two cases are different and the
# tests below pin both.
# --------------------------------------------------------------------------


def test_cgroup_limit_gets_no_paging_allowance(monkeypatch):
    """In a container, overshooting free memory is a kill, not a page-out."""
    from bg_engines.common import effective_ram_gb

    monkeypatch.setenv("ZENVYRA_HARD_MEMORY_LIMIT", "1")
    assert effective_ram_gb(0.50) == pytest.approx(0.50)
    # A 512 MB container must still collapse to the one model that always fits.
    assert models.affordable_model("birefnet-general", 0.50) == "u2netp"
    assert models.affordable_model("isnet-general-use", 0.40) == "u2netp"


def test_pagefile_host_gets_the_measured_paging_allowance(monkeypatch):
    """On a laptop the same 0.5 GB runs a real model, measured at 7.81 s."""
    from bg_engines.common import effective_ram_gb

    monkeypatch.setenv("ZENVYRA_HARD_MEMORY_LIMIT", "0")
    assert effective_ram_gb(0.50) > 0.50
    assert models.affordable_model("birefnet-general", 0.53) == "isnet-general-use"
    # The allowance is bounded: it must not wave through a model that would
    # page by more than a gigabyte and thrash for minutes.
    assert models.affordable_model("birefnet-general", 2.5) != "birefnet-general"


def test_reported_ram_is_never_the_padded_figure(monkeypatch):
    """available_ram_gb reports; effective_ram_gb gates. Never swap them.

    The degradation warning quotes available_ram_gb, so padding it would tell
    the user they had memory the machine said they did not.
    """
    monkeypatch.setenv("ZENVYRA_AVAILABLE_RAM_GB", "0.53")
    monkeypatch.setenv("ZENVYRA_HARD_MEMORY_LIMIT", "0")
    assert available_ram_gb() == pytest.approx(0.53)


def test_no_model_is_a_dead_end():
    """A model with no fallback entry loads at any RAM level and dies on ONNX.

    bria-rmbg (977 MB) was exactly this: affordable_model returned it unchanged
    on a 0.6 GB machine.
    """
    for model in models._MODEL_MIN_FREE_GB:
        chain, current, guard = [model], model, 0
        while current in models._MODEL_FALLBACK and guard < 20:
            current = models._MODEL_FALLBACK[current]
            chain.append(current)
            guard += 1
        assert chain[-1] == "u2netp", f"{model} -> {' -> '.join(chain)}"
        # And the gates must fall monotonically along that chain, or a
        # "lighter" step could be rejected where the heavier one passed.
        gates = [models._MODEL_MIN_FREE_GB.get(m, 1.0) for m in chain]
        assert gates == sorted(gates, reverse=True), f"{model}: {list(zip(chain, gates))}"
