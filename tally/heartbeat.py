# tally/heartbeat.py - Tells CloudWatch that Tally is alive, so an alarm outside this machine notices when it is not.
"""Optional. With `"heartbeat": {"namespace": "...", "metric": "...", "profile": "...", "region": "..."}` in settings,
one data point goes out after a good slow refresh. An alarm that treats missing data as a breach does the rest."""
import subprocess
from typing import Optional

from .store import CONFIG, sh


def beat(target=None, run=sh) -> Optional[str]:
    """Returns a problem to report, or None."""
    target = CONFIG.get("heartbeat") if target is None else target
    if not target:
        return None
    command = ["aws", "cloudwatch", "put-metric-data", "--namespace", target["namespace"], "--metric-name", target["metric"], "--value", "1"]
    for option in ("profile", "region"):
        if target.get(option):
            command += [f"--{option}", target[option]]
    try:
        run(command)
    except (subprocess.SubprocessError, OSError) as e:
        detail = getattr(e, "stderr", None) or e
        return f"heartbeat: {str(detail).strip()[-200:]}"
    return None
