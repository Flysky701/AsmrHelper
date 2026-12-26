"""Install the two pinned OpenMOSS snapshots for the local stereo experiment."""
from __future__ import annotations
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.setup_asmr_remake_models import DEST, get  # noqa: E402


# OpenMOSS-Team, checked using git objects or SHA-256 of the LFS files.
SNAPSHOTS = {
    "MOSS-Audio-Tokenizer-v2": ("f6e20e543b33d2c252a7ef71bdf8aa71e5ff9169", [
        ("LICENSE", 11324, "b09cd7856d58590578ee1a4f3ad45d1310a97f87"),
        ("README.md", 12976, "cf2313a42ca70b36f8bac81b0aeba57d7e265ca9"),
        ("__init__.py", 52, "be87d805388ff76659c35e7273e8c3687b55eeff"),
        ("config.json", 10166, "5a94059fa4106b43d1dc53f07efd759793d54af5"),
        ("configuration_moss_audio_tokenizer.py", 19772, "0649b97e337ad5532d1767c97e14749edbba5f06"),
        ("model-00001-of-00003.safetensors", 3978639168, "2d9f9182f17b143a23937feb87c63c08221bd28e685e4bc2fa55dcdce17fcde7"),
        ("model-00002-of-00003.safetensors", 3992738352, "d4e48106d0254fe3b00ea0707e88fc6aee076993825e108dd9cef847f9db236e"),
        ("model-00003-of-00003.safetensors", 523681336, "d0449fe1b0ef1f6045946867148d8166b9a91a58d0feca4a18b641494d0b22da"),
        ("model.safetensors.index.json", 191718, "475b2b6753b96451aa6ec35587cff28ab07b01d3"),
        ("modeling_moss_audio_tokenizer.py", 105970, "3da48dce423e8dd1e58c9225d54553350e83acdd"),
    ]),
    "MOSS-TTS-Local-Transformer-v1.5": ("d6c6076c164060c822fbc6ef9fce409cb5f99cc6", [
        ("README.md", 16442, "617d5fd3ad5df994777e12e9aef58b0abf0cea93"),
        ("__init__.py", 254, "2dcfd72a091e0ecacd0cc44d05d3bc8b8fdb69de"),
        ("added_tokens.json", 790, "9e5f284c0d74ecf9b9c006194bd5040b1fe3b640"),
        ("chat_template.jinja", 4168, "01be9b307daa2d425f7c168c9fb145a286e0afb4"),
        ("config.json", 10045, "c9e6b86a7d151bf800bb030831bba929163ad43f"),
        ("configuration_moss_tts.py", 7160, "04b453edd7077170ebbd6a3ffb8167d9af8ac458"),
        ("gpt2_decoder.py", 30896, "84c597cf1bcca240562dec1417a53fb19f47bfca"),
        ("merges.txt", 1671853, "31349551d90c7606f325fe0f11bbb8bd5fa0d7c7"),
        ("model.safetensors", 9100859544, "608f1ff64bc6caa9be836060fc7c78a15c4658c4a07b8d73c78d6f70d1b39c23"),
        ("modeling_moss_tts.py", 26379, "4891b570440663b44f0304fe44e6df3d9baf55f8"),
        ("processing_moss_tts.py", 37496, "2b15449bb1504a564207eb4c513430416864fce3"),
        ("processor_config.json", 210, "9bb021c7cc13f3e886f4be9ca326b68f6b42c461"),
        ("qwen3_decoder.py", 25473, "3756bd7033d88388d51a9e64d2fa0efd71959e84"),
        ("special_tokens_map.json", 394, "a2a920bbe1a549d19078491a836432ca805caa22"),
        ("tokenizer.json", 11423220, "06902d1fb775216338802205886a24bc715ccc606bd872a892e3d3c83ca1b9e2"),
        ("tokenizer_config.json", 5727, "5426bc4f185cb5a3f45b0c7db3d3379eb6019fed"),
        ("vocab.json", 2776833, "4783fe10ac3adce15ac8f358ef5462739852c569"),
    ]),
}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--offline",action="store_true",help="Verify local files only")
    args=ap.parse_args()
    for name, (version, entries) in SNAPSHOTS.items():
        for filename,n,h in sorted(entries, key=lambda x:x[1]):
            url=f"https://huggingface.co/OpenMOSS-Team/{name}/resolve/{version}/{filename}"
            get(url,DEST/name/filename,n,h,offline=args.offline)


if __name__=="__main__":
    main()
