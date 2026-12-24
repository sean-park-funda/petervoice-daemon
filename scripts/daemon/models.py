"""model_families(scripts/ 바로 아래 — cloud_daemon 과 같이 쓴다)를 이 데몬의 설정에 묶는다.

종류 이름(opus · fable · sonnet · haiku / astra · sol · terra · luna) → 실제 버전은 웹의 표가 정한다.
자세한 규칙은 scripts/model_families.py 머리말.
"""
import model_families
from daemon.globals import DAEMON_DIR, config, logger


def _ready():
    model_families.configure(config.get("api_url"), DAEMON_DIR / "model-current.json", logger)
    return model_families


def resolve_claude(value, default: bool = True) -> str | None:
    return _ready().resolve_claude(value, default)


def resolve_codex(value, home: str | None) -> tuple[str | None, str]:
    return _ready().resolve_codex(value, home)
