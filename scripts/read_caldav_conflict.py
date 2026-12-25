"""Offline comparison of a single caldav.conflict observation."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

from joserfc import jwe
from joserfc.jwk import ECKey


def read_pair(record: dict, key: ECKey | None) -> dict[str, bytes]:
  attrs = record["attributes"]
  if key is None:
    snapshot = json.loads("".join(attrs["inkcre.caldav.conflict.plaintext"]))
  else:
    token = "".join(attrs["inkcre.caldav.conflict.jwe"])
    result = jwe.decrypt_compact(token, key, algorithms=["ECDH-ES", "A256GCM"])
    if result.plaintext is None:
      raise ValueError("Missing snapshot")
    snapshot = json.loads(result.plaintext)
  pair = {}
  for side in ("current", "request"):
    data = snapshot[side].encode()
    if sha256(data).hexdigest() != attrs[f"inkcre.caldav.conflict.{side}_version"]:
      raise ValueError("Snapshot does not match the recorded versions")
    pair[side] = data
  return pair


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("key", type=Path, nargs="?", help="Local P-256 private PEM file")
  parser.add_argument("event", type=Path, help="A JSON record or Loki line")
  parser.add_argument("output", type=Path, help="New private directory")
  args = parser.parse_args()
  try:
    event = json.loads(args.event.read_bytes())
    key = ECKey.import_key(args.key.read_bytes()) if args.key else None
    pair = read_pair(event.get("record", event), key)
  except Exception:
    parser.error("Cannot verify the event. Check its format and the local key.")
  args.output.mkdir(mode=0o700)
  for side, data in pair.items():
    with (args.output / f"{side}.ics").open("xb") as file:
      file.write(data)


if __name__ == "__main__":
  main()
