"""Run demo.ipynb for one website and fail if it finds no data (used by the demo workflow).

    python examples/run_demo.py URL [True|False] [what to install instead of the GitHub version]
"""
import re
import sys
import tempfile
from pathlib import Path

import nbformat
from nbclient import NotebookClient

url, javascript = sys.argv[1], (sys.argv[2:] or ["False"])[0]
nb = nbformat.read(Path(__file__).with_name("demo.ipynb"), 4)
for cell in nb.cells:
    cell.source = re.sub(r'^url = ".*?"', lambda m: f'url = "{url}"', cell.source, flags=re.M)
    cell.source = re.sub(r"^uses_javascript = \w+", f"uses_javascript = {javascript}", cell.source, flags=re.M)
    if len(sys.argv) > 3:
        cell.source = re.sub(r"^%pip .*$", lambda m: f'%pip install -q "{sys.argv[3]}"', cell.source, flags=re.M)
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
    NotebookClient(nb, timeout=400, kernel_name="python3", resources={"metadata": {"path": folder}}).execute()
text = ""
for cell in nb.cells:
    for out in cell.get("outputs", []):
        text += out.get("text", "") or out.get("data", {}).get("text/plain", "") + "\n"
print(text[:3000])
if "did not work" in text or not re.search(r"[1-9]\d* records saved", text):
    sys.exit("The demo found no data.")
