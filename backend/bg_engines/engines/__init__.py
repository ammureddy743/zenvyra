from .base import Engine, EngineOutput, EngineUnavailable
from .quick import QuickEngine
from .balanced import BalancedEngine
from .portrait import PortraitEngine
from .pro import ProEngine
from .ultra import UltraEngine

ENGINES: dict[str, Engine] = {
    e.tier: e for e in (QuickEngine(), BalancedEngine(), PortraitEngine(), ProEngine(), UltraEngine())
}

__all__ = ["ENGINES", "Engine", "EngineOutput", "EngineUnavailable"]
