"""Read the version shared by the local browser and launcher."""

from pathlib import Path
import re


_source = Path(__file__).with_name("static") / "dashboard-version.mjs"
DASHBOARD_VERSION, = re.findall(r'export const dashboardVersion = "(\d+\.\d+\.\d+)";',
                                _source.read_text(encoding="utf-8"))
