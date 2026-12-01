"""Deploy Nexora to a Hugging Face Docker Space.

    hf auth login                              # once, with a write token
    uv run --with huggingface_hub python scripts/deploy_hf.py <user>/<space>

The Space must already exist (create it on huggingface.co with the Docker SDK, Blank
template). What it does:
1. Checks the Space exists and is a Docker Space; stops otherwise.
2. Copies the files git would publish (tracked + untracked, minus .gitignore) to a temp
   folder, and puts the Space metadata header on top of README.md there (your GitHub README
   is not changed).
3. Uploads that folder (binary files go through HF's storage automatically).
4. Sets the OPENAI_API_KEY secret (if given in the environment) and the server variables.

Run it again to redeploy; HF rebuilds the image on every upload.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from huggingface_hub import HfApi

ROOT = Path(__file__).resolve().parents[1]
HEADER = ROOT / "deploy" / "huggingface" / "space-header.md"

VARIABLES = {
    "NEXORA_PUBLIC": "1",
    "NEXORA_TRUSTED_PROXY_HOPS": "1",       # HF's proxy appends the visitor's address
    "NEXORA_FRAME_ANCESTORS": "https://huggingface.co",  # the Space page embeds the app
    "DAILY_TOKEN_BUDGET": "1500000",
    "AGENT_MODEL": "gpt-5.4-mini",
    "RUNS_PER_IP_PER_HOUR": "15",
    "MAX_CONCURRENT_RUNS": "3",
}


def publishable_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    return [f for f in out if (ROOT / f).is_file()]


def main(space: str) -> None:
    api = HfApi()
    if not api.repo_exists(space, repo_type="space"):
        sys.exit(
            f"Space {space} not found. Create it first at https://huggingface.co/new-space "
            "(SDK: Docker, template: Blank), then run this again."
        )
    sdk = getattr(api.space_info(space), "sdk", None)
    if sdk and sdk != "docker":
        sys.exit(f"Space {space} uses the {sdk!r} SDK; it must be a Docker Space.")

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        for rel in publishable_files():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, target)
        readme = dest / "README.md"
        readme.write_text(HEADER.read_text() + readme.read_text())
        api.upload_folder(
            repo_id=space,
            repo_type="space",
            folder_path=str(dest),
            commit_message="Deploy Nexora",
            delete_patterns=["*"],  # the Space mirrors the project exactly
        )

    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if key:
        api.add_space_secret(space, "OPENAI_API_KEY", key)
    else:
        print("OPENAI_API_KEY not set here: add it under Space settings > Variables and "
              "secrets > New secret (name OPENAI_API_KEY).")
    for name, value in VARIABLES.items():
        api.add_space_variable(space, name, value)

    user, name = space.split("/", 1)
    print(f"Deployed. Space: https://huggingface.co/spaces/{space}")
    print(f"App (direct): https://{user}-{name}.hf.space".lower().replace("_", "-"))


if __name__ == "__main__":
    if len(sys.argv) != 2 or "/" not in sys.argv[1]:
        sys.exit("usage: deploy_hf.py <hf-user>/<space-name>")
    main(sys.argv[1])
