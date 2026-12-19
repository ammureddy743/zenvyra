"""Shared test configuration.

Engine selection depends on available RAM. Before available_ram_gb() learned to
read Windows/macOS memory it always returned a hardcoded 8.0, so these tests
implicitly ran on a machine that looked roomy. Now that it reports real memory,
pin it here: a test that stubs ENGINES["balanced"] must actually reach the
balanced engine rather than degrading to quick on a busy laptop.

Tests that exercise low-memory behaviour override this with monkeypatch.
"""
import pytest


@pytest.fixture(autouse=True)
def pinned_available_ram(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ZENVYRA_AVAILABLE_RAM_GB", "8.0")


@pytest.fixture(autouse=True)
def clear_cutout_cache():
    """Start every test with an empty mask cache.

    process_background_removal caches by sha256(input bytes) + tier, which is
    right in production but wrong for a test that stubs models.segment: two
    tests feeding identical bytes with different stubbed model output would get
    the first one's cached result and silently assert nothing.
    """
    import bg_engines

    bg_engines._CUTOUT_CACHE.clear()
    bg_engines._CACHE_BYTES = 0
    yield
    bg_engines._CUTOUT_CACHE.clear()
    bg_engines._CACHE_BYTES = 0
