"""Filesystem blob store — device-uploaded bytes are stored VERBATIM (§0).

Layout under DATA_DIR:
  sessions/<session_id>.ndjson.gz                              (stored as-is)
  captures/<session_id>/<kind>/<shot_number>                   (stored as-is)
"""

from pathlib import Path


class BlobStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def session_blob(self, session_id: str) -> Path:
        path = self.root / "sessions" / f"{session_id}.ndjson.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def capture_blob(self, session_id: str, kind: str, shot_number: int) -> Path:
        path = self.root / "captures" / session_id / kind / str(shot_number)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def write_atomic(path: Path, data: bytes) -> None:
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)
