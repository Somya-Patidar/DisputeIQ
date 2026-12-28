"""Explicit, resumable one-time setup. Only pinned model artifacts cross the network."""

from huggingface_hub import hf_hub_download

from app.retrieval.embedding import DIRECTORY, FILES, MODEL, REVISION, verify


def main() -> None:
    for name in FILES:
        target = DIRECTORY / name
        if not target.exists():
            hf_hub_download(MODEL, name, revision=REVISION, local_dir=DIRECTORY, token=False)
        verify(name, target.read_bytes())
    print("Verified", MODEL, REVISION)


if __name__ == "__main__":
    main()
