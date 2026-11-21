"""Assemble the folder to upload to the Hugging Face Space (public site only, no personal files, no keys).

Usage:  python tools/make_space.py          -> writes space-build/ (upload its contents to the Space)
"""
import pathlib
import shutil

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "space-build"
KEEP = ["app.py", "street.py", "city.py", "requirements.txt", "static", "hosting/huggingface/Dockerfile",
        "hosting/huggingface/README.md"]

if OUT.exists():
    shutil.rmtree(OUT)
OUT.mkdir()
for item in KEEP:
    src = ROOT / item
    if src.is_dir():
        shutil.copytree(src, OUT / item, ignore=shutil.ignore_patterns("*.pyc", "__pycache__"))
    else:
        dst = OUT / (pathlib.Path(item).name if item.startswith("hosting/") else item)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
# the Space's README.md is the one in hosting/huggingface, and its Dockerfile is at the top level
shutil.move(str(OUT / "README.md"), str(OUT / "README.md"))
for name in ("Dockerfile",):
    pass
bad = [p for p in OUT.rglob("*") if p.name in {".env", "state.json", "neighbors.json", "allow.json", "jids.json"} or "auth" in p.parts]
assert not bad, bad
print("wrote", OUT, sum(1 for _ in OUT.rglob('*') if _.is_file()), "files")
