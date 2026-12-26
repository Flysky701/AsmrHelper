import numpy as np
import pytest
import soundfile as sf

from src.asmr_eval.taxonomy import classify, pool, score_batch, validate_inputs
from src.asmr_remake.common import pcm_sha, sha


def test_row_failure_does_not_drop_other_observations(tmp_path):
    p = tmp_path / "short.wav"
    x = np.linspace(-.01, .01, 1600, dtype="f")
    sf.write(p, x, 16000, subtype="FLOAT")
    source = dict(path=str(p), sha256=sha(p), pcm_sha256=pcm_sha(x))
    sf.write(tmp_path / "wrong.wav", x, 8000)
    items = [dict(source, id="a"), dict(source, id="b", sha256="bad"), dict(source, id="c"),
             dict(id="d", path=str(tmp_path / "wrong.wav")), dict(source, id="e", pcm_sha256="bad")]

    def evaluate(batch):
        if len(batch) > 1:
            raise RuntimeError("synthetic batch failure")
        return [{"S_WHIS": {"mean": 3.5}}]

    validate_inputs(items)
    result = score_batch(items, evaluate)
    assert [v["id"] for v in result] == list("abcde")
    assert [v["id"] for v in result if "error" in v] == list("bde")
    assert result[0]["scores"] == result[2]["scores"] == {"S_WHIS": 3.5}
    with pytest.raises(ValueError, match="Duplicate"):
        validate_inputs(items + items[:1])
    with pytest.raises(ValueError, match="Empty"):
        validate_inputs([])


def test_encoder_pool_ignores_padding_and_preserves_head_order():
    torch = pytest.importorskip("torch")
    high = torch.tensor([[[1.], [3.], [5.], [7.], [900.]]])
    assert np.array_equal(pool(high, high + 1, [1280]), [[2., 6., 3., 7.]])
    head = {
        "pca_mean": np.zeros(4), "pca_components": np.eye(4),
        "label_to_val": {"0": 5, "1": 1},
        "model_state": {"net.0.weight": torch.eye(4), "net.0.bias": torch.zeros(4),
                        "net.2.weight": torch.zeros(2, 4), "net.2.bias": torch.tensor([0., np.log(3.)]).float()},
    }
    result = classify(np.ones((1, 4)), {"METL": head})[0]["METL"]
    assert result["value"] == 1
    assert result["confidence"] == pytest.approx(.75)
    assert result["mean"] == pytest.approx(2.)
