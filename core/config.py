from decimal import Decimal
from pathlib import Path

import yaml


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "utils" / "contract.yaml"
DATA_DIR = DEFAULT_CONFIG_PATH.parent.parent / "data"


def load_config(path=DEFAULT_CONFIG_PATH):
    """Load the contract and resolve its notice files relative to the YAML."""
    config_path = Path(path).resolve()
    with config_path.open(encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file)

    for job in config.get("jobs", {}).values():
        idle_time = job.get("idle_time", {})
        if notice_file := idle_time.get("notice_file"):
            idle_time["notice_file"] = str((config_path.parent / notice_file).resolve())
    return config

def D(value):
    return Decimal(str(value))

def location_key(cfg, kind, text):
    """Map invoice wording to a config key. kind is 'origins' or 'destinations'."""
    low = text.lower()
    for key, loc in cfg["locations"][kind].items():
        if any(n.lower() in low for n in [loc["name"], *loc["aliases"]]):
            return key
    raise ValueError(f"unknown location: {text!r}")

def freight_rate(cfg, origin, dest):
    for r in cfg["freight"]["routes"]:
        if (r["origin"], r["dest"]) == (origin, dest):
            return D(r["rate_per_ton"])
    raise ValueError(f"no contract rate for {origin} to {dest}")
