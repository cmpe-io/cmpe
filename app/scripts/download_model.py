"""
Download a model from Hugging Face into MODEL_ROOT/<name>/<version>/ with the
layout the analyzers expect:

    /models/<name>/<version>/
        metadata.yaml          # labels, signals, runtime, base_model
        model/                 # HF snapshot

Run as part of the cmpe-model-seed Job (Helm pre-install/pre-upgrade hook).
With --s3-upload, also uploads the resulting layout to
s3://$S3_BUCKET/$S3_PREFIX/<name>/<version>/, writing metadata.yaml last as
the completion marker. The Job re-runs are idempotent — models already in S3
are skipped via head_object on metadata.yaml.

Reads models/<model>/config.yaml for HuggingFace repo IDs and version metadata.
"""
import argparse, os, sys, warnings
from pathlib import Path

import yaml

warnings.filterwarnings("ignore", category=FutureWarning, module="huggingface_hub")

MODELS_DIR = Path(os.getenv("MODELS_CONFIG_DIR", "/workspace/models"))
MODEL_ROOT = Path(os.getenv("MODEL_ROOT", "/models"))


# ── S3 (used by the k8s seed Job; IRSA SA provides credentials) ────────────────

def _s3():
    import boto3                       # boto3 is shipped in the model-pull image
    return boto3.client("s3", region_name=os.getenv("AWS_DEFAULT_REGION") or None)

def _s3_bucket_prefix():
    bucket = os.getenv("S3_BUCKET")
    if not bucket:
        return None, None
    return bucket, os.getenv("S3_PREFIX", "models").strip("/")

def s3_model_present(model: str, version: str) -> bool:
    """metadata.yaml is the completion marker — present ⇒ full model is in S3."""
    bucket, prefix = _s3_bucket_prefix()
    if not bucket: return False
    from botocore.exceptions import ClientError
    key = f"{prefix}/{model}/{version}/metadata.yaml"
    try:
        _s3().head_object(Bucket=bucket, Key=key); return True
    except ClientError:
        return False

def upload_to_s3(model_dir: Path, model: str, version: str):
    """Upload model files. SHA256 of each non-meta file is collected into
    checksums.txt (sha256sum format) and uploaded just before metadata.yaml;
    metadata.yaml is last so its presence still marks the model fully uploaded.
    Analyzers verify on disk with `sha256sum -c checksums.txt` in the init container."""
    import hashlib
    bucket, prefix = _s3_bucket_prefix()
    if not bucket:
        print("S3_BUCKET not set — skipping S3 upload"); return
    c = _s3()
    files, meta = [], None
    for p in model_dir.rglob("*"):
        if not p.is_file(): continue
        rel = p.relative_to(model_dir).as_posix()
        if rel == "metadata.yaml":
            meta = p
        elif rel == "checksums.txt":
            continue              # regenerated below
        else:
            files.append((p, rel))

    # 1) Upload non-meta files, collecting SHA256s as we go.
    lines = []
    for local, rel in sorted(files, key=lambda x: x[1]):
        h = hashlib.sha256()
        with open(local, "rb") as f:
            for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
                h.update(chunk)
        sha = h.hexdigest()
        lines.append(f"{sha}  {rel}")
        key = f"{prefix}/{model}/{version}/{rel}"
        print(f"  s3://{bucket}/{key}  sha256={sha[:12]}")
        c.upload_file(str(local), bucket, key)

    # 2) Upload checksums.txt (integrity manifest).
    body = ("\n".join(lines) + "\n").encode()
    key = f"{prefix}/{model}/{version}/checksums.txt"
    print(f"  s3://{bucket}/{key}  (integrity manifest, {len(lines)} files)")
    c.put_object(Bucket=bucket, Key=key, Body=body)

    # 3) metadata.yaml LAST — its presence in S3 marks the model fully uploaded.
    if meta is not None:
        key = f"{prefix}/{model}/{version}/metadata.yaml"
        print(f"  s3://{bucket}/{key}  (completion marker)")
        c.upload_file(str(meta), bucket, key)

KNOWN_LABEL_MAP = {
    "toxic": "toxicity", "severe_toxic": "toxicity", "obscene": "sexual_content",
    "threat": "threat", "insult": "targeted_abuse", "identity_hate": "hate",
    "hate": "hate", "hate speech": "hate", "offensive": "toxicity",
    "normal": None, "non-hate": None, "neither": None,
    "abusive": "toxicity", "violence": "threat",
    "self-harm": "self_harm", "self_harm": "self_harm",
    "sexual": "sexual_content", "graphic": "graphic_violence",
    "harassment": "targeted_abuse",
    "harassment_threatening": "threat", "harassment/threatening": "threat",
    "hate_threatening": "hate", "hate/threatening": "hate",
    "self_harm_instructions": "self_harm", "self_harm_intent": "self_harm",
    "self-harm/intent": "self_harm", "self-harm/instructions": "self_harm",
    "sexual_minors": "sexual_content", "sexual/minors": "sexual_content",
    "violence_graphic": "graphic_violence", "violence/graphic": "graphic_violence",
}

EXPLICIT_LABEL_MAPS = {
    "ifmain/ModerationBERT-En-02": {
        0:"harassment", 1:"harassment_threatening", 2:"hate", 3:"hate_threatening",
        4:"self_harm", 5:"self_harm_instructions", 6:"self_harm_intent",
        7:"sexual", 8:"sexual_minors", 9:"violence", 10:"violence_graphic",
        11:"self-harm", 12:"sexual/minors", 13:"hate/threatening",
        14:"violence/graphic", 15:"self-harm/intent",
        16:"self-harm/instructions", 17:"harassment/threatening",
    }
}

ALL_SIGNALS = ["toxicity","hate","threat","sexual_content","self_harm","nudity","graphic_violence","targeted_abuse"]


def build_label_map(id2label: dict) -> dict:
    return {label.lower().strip(): sig
            for label in id2label.values()
            if (sig := KNOWN_LABEL_MAP.get(label.lower().strip()))}


def download(model: str, version) -> Path:
    """Download into MODEL_ROOT/<model>/<version>/. Returns that directory."""
    config_path = MODELS_DIR / model / "config.yaml"
    if not config_path.exists():
        print(f"ERROR: config not found at {config_path}", file=sys.stderr); sys.exit(1)

    cfg      = yaml.safe_load(config_path.read_text())
    versions = cfg.get("versions", {})
    if not versions:
        print("ERROR: no versions defined in config.yaml", file=sys.stderr); sys.exit(1)
    if version is None:
        version = list(versions.keys())[-1]
    if version not in versions:
        print(f"ERROR: version '{version}' not in {list(versions.keys())}", file=sys.stderr); sys.exit(1)

    version_cfg = versions[version]
    model_type  = cfg.get("type", "transformers")

    model_dir = MODEL_ROOT / model / version
    model_dir.mkdir(parents=True, exist_ok=True)
    meta_path = model_dir / "metadata.yaml"

    # OCR: no weights, just metadata.
    if model_type == "ocr":
        if not meta_path.exists():
            meta = {"name": model, "version": version, "type": "ocr",
                    "engine": cfg.get("engine","easyocr"), "lang": cfg.get("lang","en"),
                    "signals": ["extracted_text"]}
            meta_path.write_text(yaml.dump(meta, default_flow_style=False))
            print("Generated metadata.yaml (OCR)")
        print("OCR — no weights to download")
        return model_dir

    # Transformers (text / image).
    source = cfg["source"]
    dest   = model_dir / "model"

    print(f"Fetching config from {source} ...")
    from transformers import AutoConfig
    hf_config = AutoConfig.from_pretrained(source)
    id2label  = {str(k): v for k, v in hf_config.id2label.items()}
    print(f"Labels: {id2label}")

    explicit = EXPLICIT_LABEL_MAPS.get(source)
    if explicit:
        id2label = {str(k): v for k, v in explicit.items()}
        hf_config.id2label = explicit

    if not meta_path.exists():
        if model_type == "transformers-image":
            meta = {"name": model, "version": version, "task": "image-classification",
                    "runtime": "transformers-image", "model_file": "model",
                    "base_model": source,
                    "signals": cfg.get("signals", ["nudity","sexual_content","graphic_violence"])}
        else:
            label_map = build_label_map(id2label)
            covered   = list(set(label_map.values())) or ALL_SIGNALS
            meta = {"name": model, "version": version, "task": "multilabel-classification",
                    "runtime": "transformers", "model_file": "model", "base_model": source,
                    "signals": covered,
                    "input":  {"type":"text", "max_length":512},
                    "output": {"type":"probabilities", "activation":"sigmoid"},
                    "label_map":  label_map, "raw_labels": id2label}
        meta_path.write_text(yaml.dump(meta, default_flow_style=False, allow_unicode=True))
        print("Generated metadata.yaml")

    if dest.exists():
        print(f"Model already on disk: {dest}")
    else:
        dest.mkdir(parents=True, exist_ok=True)
        print(f"Downloading {source} -> {dest}")
        if model_type == "transformers-image":
            from transformers import AutoImageProcessor, AutoModelForImageClassification
            AutoImageProcessor.from_pretrained(source).save_pretrained(str(dest))
            AutoModelForImageClassification.from_pretrained(source).save_pretrained(str(dest))
        else:
            from transformers import AutoModelForSequenceClassification, AutoTokenizer
            AutoTokenizer.from_pretrained(source).save_pretrained(str(dest))
            AutoModelForSequenceClassification.from_pretrained(source).save_pretrained(str(dest))
        print(f"Done: {dest}")
    return model_dir


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--model",   required=True)
    p.add_argument("--version", default=None)
    p.add_argument("--s3-upload", action="store_true",
                   help="Upload to s3://$S3_BUCKET/$S3_PREFIX/<model>/<version>/. "
                        "Idempotent — skips models whose metadata.yaml is already there.")
    a = p.parse_args()

    # resolve the version we will actually fetch (mirrors download() logic)
    cfg = yaml.safe_load((MODELS_DIR / a.model / "config.yaml").read_text())
    versions = list(cfg.get("versions", {}).keys())
    version = a.version or versions[-1]

    if a.s3_upload and s3_model_present(a.model, version):
        print(f"{a.model}:{version} already in S3 — skipping download")
        return

    model_dir = download(a.model, version)

    if a.s3_upload:
        upload_to_s3(model_dir, a.model, version)


if __name__ == "__main__":
    main()
