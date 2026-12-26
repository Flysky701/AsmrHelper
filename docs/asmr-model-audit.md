# 旧版 ASMR 跨语言替换的听感与模型对照

本次复核只覆盖 `studio4` 已交付的六组旧样片及其存档对照。核心问题是换语言后，哪一条更像原作者的语气，以及能否定位成品中的电音。**四套模型均未接入生成、选片、重试或放行流程。**

- **语气可以参考 AutoPCP 做同句排序。** 在有分歧的 42 对成品里，它把较贴近原声的一条排在前面 34 次，六组等权平均为 76.25%。跨句区分明显语气问题的 AUROC 仅 0.593。第六组的「吸气」句就出现了排反的情况。
- **电音需要听过程对照。** 第六组两句的四段 TTS 直出均被评为电音 0、语气偏差 2–3。原速拼接后电音均为 1，只调时长后均升至 2，旧混音均为 3。这两句支持语气问题在生成时已经存在，时长处理又加重了电音。它们不足以给其他句子归因，也无法量化各个处理步骤贡献了多少。
- **固定阈值会误导。** 官方补零后，降噪、编码压缩和相位声码器三个检测器各自命中了全部 15 条明显电音，也各自误报了其余 69 条。去掉补零后仍有漏报和误报。

此文是存档的六组研发复核。当前实验仅处理日语和英语转中文。下文所列录音及评分明细仅保存在本地。历史组别 04 和 05 的同一说话人以 `texture/speaker-b/` 为存档目录别名。

## 谁听了什么

复核前已知 **06 左右呼吸引导，中文·吸气**（`G06-T01`）有明显电音和语气问题。该反馈按版本记录，不据此标注具体字词或故障起点。

逐窗分数来自同一底层 AI 模型分工完成的原生音频试听。每轮先听原声，后听打乱顺序、隐藏版本名的候选。主评者已知系列背景与既有问题，语言和声音仍可能暴露版本。每个候选只保留一次判断，无法估计独立听众间的一致性。

| 组别 | 内容与目标语言 | 原话窗口 | 成品候选窗口 | 匿名试听分工 | AutoPCP 语气排对 / 可判对 |
| --- | --- | ---: | ---: | --- | ---: |
| G01 | 轻声按摩，日转中 | 8 | 32 | A | 14 / 16 |
| G02 | 开瓶，日转中 | 4 | 12 | B | 6 / 6 |
| G03 | 精油，日转中 | 4 | 12 | B | 6 / 6 |
| G04 | 轻声耳语，意转中、英 | 3 | 9 | C | 3 / 5 |
| G05 | 轻叩，英转中、日、意 | 1 | 4 | C | 2 / 4 |
| G06 | 左右呼吸引导，日转中 | 6 | 18 | A | 3 / 5 |

G02 第一窗有一次额外试听，主表仅取分配给 B 的记录。G06 经过压缩音频初听和无损 PCM 复核。A、B、C 分别留下 72、24、13 条记录，共 **109 条、191.738 秒**。其中 87 条是旧成品，另有 10 条后续方案、8 条处理阶段与 4 条 TTS 直出。后 22 条只用于单独诊断。

匿名听感和判定规则在 2026-12-19 18:16:19 UTC 冻结。此时未按真实模型结果或解码表修改评分。听感文件 `listening.lock.json` 的 SHA-256 为 `3e294202fdd67324e9aa0b6dc3047ed60bc0d35e28eb56db8cbc36d875052d94`。原始记录可按 `scores.csv` 的 `trial` 回查，`key.json` 将匿名编号映射回音频 ID。

## 样本和统计口径

| 输入 | 数量 | 合计秒数 | 用途 |
| --- | ---: | ---: | --- |
| 原话窗口 | 26 | 49.456 | 同句参照，不赋电音阴性标签 |
| 旧成品窗口 | 87 | 167.354 | 主分析，中文 78、英语 6、意语 2、日语 1 |
| 干声 dry | 48 | 97.201 | 配对预测成品听感 |
| 人声轨 stem | 28 | 45.586 | 部分已含声场或均衡处理 |
| 整轨 full | 26 | 439.060 | 6 条原作、20 条成品，只做覆盖和截断检查 |
| 非台词对照 control | 13 | 32.277 | 揉擦、气息、瓶盖、轻笑、口腔音、轻叩等，未标注 |
| 后续方案 later | 10 | 11.520 | G06 两句各五条 |
| 过程片段 stage | 10 | 10.843 | 两条原声参照、八条处理产物 |
| 生成直出 raw | 4 | 4.325 | G06 两句各两条 |
| 总计 | 252 | 857.622 | 时长 0.326–24 秒，229 种不同解码波形 |

清单中有 55 种来源文件摘要。整轨、窗口、干声和人声轨互相重叠，合计时长包含重复内容。四套结果各有 252 条，输入 PCM 摘要均与清单一致。主分析的 87 条中有 77 种不同波形。重复项集中于 G04 和 G06，六组重复波形内两维评分都一致。

[切窗脚本](../scripts/asmr_eval_set.py)从 48 kHz 原始文件按固定时间取样。原话两耳能量差小于 3 dB 且中置信号能量大于强侧的 15% 时取双耳均值，否则选强耳。同窗候选沿用原话选耳，单声道直接使用，整轨取双耳均值。按 1∶3 多相重采样至 16 kHz 单声道浮点，以 RMS 0.05 为目标并限制峰值至 0.80。峰值限制会留下响度差。这一步没有去静音或拉伸。该协议无法评估双耳定位、8 kHz 以上纹理或非编辑区逐采样保真。

- 试听将电音与语气偏差分开记 0–3 分。电音关注颤动、数字颗粒和重影，语气关注重音、力度、意图和收尾。0–1 归为无明显问题，2–3 归为明显问题，−1 表示听不清或无法判定，按维度排除。
- 仅比较同一原作、同一原话窗口下不同候选。听感同分的对不计，模型差值绝对值小于 `1e-8` 的对计半分。**同句一致率 =（排对数 + 0.5 × 模型打平数）/ 可判对数**。组均值先分别计算每组一致率，再对有比较的组等权平均。多对可能共享同一条音频。
- 语气可评 83 条，明显偏差 35 条，其余 48 条，弃判 4 条。排除 57 对听感同分后，16 个窗口贡献 42 对。电音可评 84 条，明显 15 条，其余 69 条，弃判 3 条。排除 64 对听感同分后，15 个窗口贡献 38 对。
- AUROC 把所有可评的明显项和其余项两两比较，允许跨句。组别、语言、语速和背景可能混入其中。只有 LAION 伪影分数按预定的 `≥ 0.5` 统计命中和误报。没有从本批答案挑阈值，没有用听感训练模型。

## 语气相似度

| 方法 | 排对 / 排反 / 打平 | 同句一致率 | 组均值 | 跨句 AUROC | 只看跨 2 分界线的 34 对，排对 / 排反 / 打平 |
| --- | ---: | ---: | ---: | ---: | ---: |
| AutoPCP | 34 / 8 / 0 | 80.95% | 76.25% | 0.593 | 27 / 7 / 0 |
| Voice-Taxonomy-57 七维距离 | 18 / 24 / 0 | 42.86% | 36.04% | 0.543 | 14 / 20 / 0 |
| Voice Tagging 标签距离 | 12 / 16 / 14 | 45.24% | 48.54% | 0.475 | 9 / 15 / 10 |
| 本地韵律距离，辅助基线 | 25 / 17 / 0 | 59.52% | 57.36% | 0.589 | 19 / 15 / 0 |

**AutoPCP** 将同句原声和候选分别送入 XLSR-53，取第 9 层特征，去掉无效帧、均值池化、L2 归一化，再取比较器双向输出的平均。原分越高说明表达意图越接近，比较表取负值作为偏差量。26 条原话自比为 4.582–5.629，13 条非台词自比也有 4.672–5.186。结果不裁到 1–4，也不能把原声自比分当合格线。

- 命中例见 `G03-W01`，精油第一句 1.825–3.965 秒。T01 的气声连贯，语气偏差 1，AutoPCP 为 3.629。T03 重音分组像介绍产品，偏差 2，分数降至 2.670。
- 失败例见 `G06-W03`，4.094–5.071 秒。T02 仍留有尾音上扬，偏差 1，得 3.419。已知有问题的旧 T01 更像口令，偏差 3，却得 3.756。另一处反例是 `G04-W01`，英语实录的重音节奏偏离，偏差 2，得 3.777，超过偏差 0 的中文 T01 的 3.555。
- 按组、窗口和 PCM 摘要合并重复项，听感取可评记录的中位数，AutoPCP 为 33/41。排除 G06 后为 31/37，限中文候选为 29/33。三次复核沿用同一批听感，缺乏独立外部验证。

**Voice-Taxonomy-57** 保留 57 维类别、类别概率和期望值。语气距离取 `S_ASMR、S_WHIS、RESP、WARM、TENS、EMPH、TEMP` 七维与原话的期望值绝对差，再求均值。G03 排对 6/6，G02 为 0/6，G05 为 0/4。G02 第二句 T01 与 T03 的语气偏差为 0 和 1，模型距离却是 0.422 和 0.221。

**Voice Tagging** 将英文描述按逗号分成标签，去除首尾空格、转小写、去重，以 1 减 Jaccard 相似度比较。87 条成品只出现 41 种完整标签串，没有任何一条包含 `whisper` 或 `asmr`。G01 第六句四个候选与原话的标签距离都等于 1，无法排出末音走向的差异。辅助的[本地韵律距离](../src/asmr_remake/prosody.py)比较发声比例、音高、轮廓、气声、能量、频谱及长度，G03 为 6/6，G06 为 0/5。

## 电音和伪影

[LAION 官方推理](https://huggingface.co/laion/speech-artifact-detectors/blob/9fba0fdad96e322df0c24321b7b730dbf829a1f2/speech_artifact_detector.py)将短音频右补零到 10 秒，长音频只取前 10 秒。`official_*` 严格照做，`native_*` 在同一时间范围内不加尾零。最短输入 0.326 秒，满足不补零运行所需的 0.240 秒。下表二者均用同一批 38 个电音可判对。**命中 / 误报**分母分别为 15、69。最后两列是无标签的 26 个原话和 13 个触发音等对照各自的报警数，不能当成误报数。

| 检测器 | 官方一致率 | 官方命中 / 误报 | 原长一致率 | 原长命中 / 误报 | 官方原话 / 对照 | 原长原话 / 对照 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `stft_classifier` | 65.8% | 14 / 63 | 71.1% | 3 / 19 | 25/12 | 5/3 |
| `waveform_1d` | 50.0% | 11 / 56 | 50.0% | 10 / 48 | 21/9 | 18/8 |
| `mel_classifier` | 63.2% | 2 / 28 | 46.1% | 8 / 46 | 10/7 | 19/9 |
| `spectral_denoising` | 44.7% | 15 / 69 | 36.8% | 8 / 15 | 26/13 | 6/4 |
| `pitch_correction` | 63.2% | 0 / 0 | 53.9% | 6 / 7 | 0/0 | 5/4 |
| `codec_compression` | 47.4% | 15 / 69 | 60.5% | 0 / 0 | 26/13 | 0/1 |
| `comb_filtering` | 47.4% | 0 / 0 | 42.1% | 0 / 0 | 0/0 | 0/0 |
| `phase_vocoder` | 63.2% | 15 / 69 | 60.5% | 3 / 14 | 26/13 | 6/6 |
| `bandwidth_limitation` | 73.7% | 13 / 46 | 76.3% | 0 / 0 | 18/10 | 0/2 |
| `clipping_distortion` | 57.9% | 15 / 66 | 57.9% | 1 / 12 | 25/11 | 6/1 |

原长 STFT 在同句可判对中排对 27/38，只看分界线两侧时排对 13/16，但按 0.5 阈值就漏掉 12/15。`G06-T01-W03` 的电音为 3，STFT 为 0.971，命中。`G06-T01-W04` 也为 3，STFT 却只有 0.002。`G02-T01-W03` 的「抹在手上」没有明显颤动，电音为 0，STFT 却达到 1.000。原长限带检测排对 29/38，在 84 条可评成品中从未达到阈值。原长梳状滤波也没有报出任何一条。十个模型分别针对特定处理痕迹，听感上的电音涵盖更广，无法从某个检测器的名字推断实际使用了哪种算法。

226 个短输入在两种预处理下共有 1,173/2,260 个分数跨过 0.5，每条至少有一个。编码压缩报警由原长 5 条变为补零 226 条，相位声码器由 43 条变为 226 条。另有 26 条整轨超过 10 秒，官方处理总共略去了 179.060 秒。补充实验将这 26 条整轨均分成 57 个互不重叠的 5.65–9.25 秒片段，完整覆盖 439.060 秒。逐段原长分按样本量加权后，与首 10 秒相比有 15/260 项跨过阈值，涉及 11 条整轨。该补充结果单存 `artifacts/full_windows.json`，没有覆盖主表。

**金属感和重复颗粒。** Taxonomy 的 `METL` 期望值排对 20/38，组均值 53.31%，AUROC 0.562。减去同窗原声后排序不变，跨句 AUROC 为 0.595。事后探索的[波形重复检测](../src/asmr_remake/quality.py)用 40 毫秒窗、10 毫秒步长，在两个频带检查共同的 0.7–22 毫秒延迟。`repeat_fraction` 是相关指标达到 0.26 的帧占全部分析帧的比例。它排对 18、排反 19、打平 1，一致率 48.68%，跨句 AUROC 却有 0.723。G06 的 D4 原声也达到 0.868，高于旧混音的 0.783。真实发声周期、反射和触发音都可能抬高分数。

**对照的边界。** 两个采用原作者真实目标语录音的成品窗口是 `G04-T03-W01` 和 `G05-T04-W01`，电音分别评为 0 和 1，语气偏差均为 2。原长 STFT 均低于 0.5，原长 Mel 均高于 0.5。前者的英语实录只覆盖第一句。这两条已计入主表，不能把整轨当成纯实录，也不能重复计为独立对照。

## 换成干声或人声轨，能否更好预测成品

76 个成品窗口能找到同一版本、同一时间的声音轨，其中干声 48 条，可能已有均衡、声场等加工的人声轨 28 条。`G01-T04` 与 `G04-T03` 缺少对应轨，排除 11 个窗口。两边都以**同一份成品听感**为评价依据。没有给干声另造听感标签。语气和电音各有 73 条可评，分别可比较 27 对和 23 对。

| 判据 | 成品一致率 | 干声或人声轨一致率 | 两种输入的分数绝对差中位数 |
| --- | ---: | ---: | ---: |
| AutoPCP | 74.1% | 70.4% | 0.437 |
| 七维语气距离 | 29.6% | 51.9% | 0.071 |
| 标签距离 | 50.0% | 48.1% | 0.056 |
| 本地韵律距离 | 59.3% | 63.0% | 0.099 |
| METL | 43.5% | 73.9% | 0.411 |
| 原长 STFT | 65.2% | 39.1% | 0.077 |
| 原长限带 | 69.6% | 69.6% | 0.00042 |
| 重复颗粒比例 | 41.3% | 26.1% | 0.053 |

METL 从排对 10/23 升到 17/23，原长 STFT 从 15/23 降到 9/23。后者在 13 条明显电音上的命中从 2 次变为 3 次，在其余 60 条上的误报从 17 次变为 30 次。更换模型输入会改变判断方向。不能把声音轨当成最终交付物的通用替代样本。

## 06 左右呼吸引导的两句过程对照

D3 对应「吸气」4.094–5.071 秒，D4 对应「握紧」6.263–7.590 秒。`raw` 是生成器原始片段，`cut` 是按原速拼接，`duration` 只改长度，`duration_pitch` 同时改长度和音高，`mixed` 是旧中文混音。原始候选各自长度不同，不能把每条直出都当作后续步骤的一一对应输入。表中「电 / 语」为独立匿名试听给出的电音和语气偏差，越低越好。AutoPCP 越高越接近参照，后三列是诊断量。

| ID | 秒 | 电 / 语 | AutoPCP | METL | 原长 STFT | 重复比例 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `D3-jp` | 0.977 | 参照 | 5.301 | 4.011 | 0.943 | 0.362 |
| `D3-raw_L1` | 0.780 | 0 / 3 | 3.257 | 3.141 | 0.006 | 0.467 |
| `D3-raw_L4` | 0.920 | 0 / 2 | 3.040 | 3.864 | 0.002 | 0.438 |
| `D3-cut` | 0.738 | 1 / 2 | 3.038 | 3.780 | 0.058 | 0.500 |
| `D3-duration` | 0.977 | 2 / 1 | 3.787 | 3.879 | 0.096 | 0.691 |
| `D3-duration_pitch` | 0.977 | 2 / 2 | 3.760 | 3.889 | 0.217 | 0.691 |
| `D3-mixed` | 0.977 | 3 / 3 | 3.756 | 4.137 | 0.972 | 0.681 |
| `D4-jp` | 1.327 | 参照 | 5.629 | 4.495 | 0.004 | 0.868 |
| `D4-raw_R2` | 1.655 | 0 / 2 | 3.588 | 4.094 | 0.005 | 0.333 |
| `D4-raw_R4` | 0.970 | 0 / 2 | 3.385 | 2.787 | 0.004 | 0.468 |
| `D4-cut` | 0.889 | 1 / 2 | 3.351 | 3.307 | 0.014 | 0.600 |
| `D4-duration` | 1.327 | 2 / 1 | 3.852 | 4.276 | 0.004 | 0.791 |
| `D4-duration_pitch` | 1.327 | 3 / 1 | 4.140 | 3.862 | 0.006 | 0.798 |
| `D4-mixed` | 1.327 | 3 / 1 | 4.131 | 3.998 | 0.002 | 0.783 |

- **D3** 原速拼接时两个字收得太急，延长后语气偏差从 2 降到 1，第二字出现细颤。再加音高处理后语气偏差回到 2，旧混音里「气」的抖动和下落更明显。D3 原话的原长 STFT 本来就达 0.943。
- **D4** 延长后语气偏差也从 2 降到 1，加入音高处理后「紧」的颤动从 2 升到 3，语气仍接近原声。旧混音的原长音高校正分约 0.000055。真实加工过的片段也可能检不出来。
- 12 个已评分的过程与直出片段中，AutoPCP 语气排序为 16/20，METL 电音排序为 20/26，重复颗粒为 23/26。只看两句的 6 个旧成品和 10 个后续版本，AutoPCP 为 30/35，METL 为 36/44，原长 STFT 为 11/44。两句都来自同一组，且与主表交叠。这个局部表现不代表六组的总体效果。

## 合成信号检查

这些信号用于核对实现和干扰因素，没有加入匿名试听统计。

- `taxonomy/parity.json` 用静音、250 Hz 正弦和噪声对照固定版官方推理，三条共 171 个类别均相同，特征最大差为 0。静音的 METL 最高概率类别为 5，`S_ASMR` 也为 5。
- `tagging/mask-check.json` 在静音、模拟有声信号和滤波噪声上比较掩码及批处理方式，三种方式各三条的 token 和文本都一致。静音仍生成自然、流利、正常音量等标签。
- `artifacts/synthetic-results.json` 记录 10 个合成控制。1 秒白噪声的 STFT 从 0.00494 升到补零后的 0.99736。3 秒有色噪声只加 12 dB 增益、峰值仍为 0.532，原长 STFT 就从 0.99990 降到 0.12842。同 RMS 的 3.5 毫秒梳滤、3.6 kHz 低通分别被相应检测器检出，人工硬削波的原长削波分却约为 1.83 × 10⁻⁸。
- `autopcp/parity.json` 对照 [Stopes 官方比较器](https://github.com/facebookresearch/stopes/blob/main/stopes/eval/auto_pcp/audio_comparator.py)，仅适配音频读入和批次调度。六对合成信号涵盖自比、换序、静音和噪声，最大绝对差为 4.77 × 10⁻⁷。

## 模型来源、许可和运行记录

本次使用公开可下载的本地权重，音频留在本机。未申请受限的 [SeamlessExpressive 合成模型](https://huggingface.co/facebook/seamless-expressive)，也未提交登录信息或授权表单。独立 AutoPCP 比较器有单独的公开下载地址。权重的许可与录音、声音授权及成品分发权限分开核对。

| 组件与官方说明 | 固定版本或文件 SHA-256 | 模型卡许可 |
| --- | --- | --- |
| [LAION Voice-Taxonomy-57](https://huggingface.co/laion/Voice-Taxonomy-57) | `1b943fc60913763293449affc40e581fbbe0296c` | Apache-2.0 |
| 配套 [BUD-E-Whisper](https://huggingface.co/laion/BUD-E-Whisper) 和 [V1.1](https://huggingface.co/laion/BUD-E-Whisper_V1.1) | `9400e6740ea103bf619a4ce66374576fab8a4e23`、`9a4b11214f2f37e87a05dc75a51edd472e7bba59` | 均为 CC BY 4.0，保留署名 |
| [LAION voice-tagging-whisper](https://huggingface.co/laion/voice-tagging-whisper) | `dc223dda0fabb29a90a9d8c16b1e8ae5ff0988fe` | Apache-2.0 |
| [Whisper Small](https://huggingface.co/openai/whisper-small) 处理器，仅分词及特征配置 | `973afd24965f72e36ca33b3055d56a652f456b4d` | Apache-2.0 |
| [LAION speech-artifact-detectors](https://huggingface.co/laion/speech-artifact-detectors) 十个分类器 | `9fba0fdad96e322df0c24321b7b730dbf829a1f2` | Apache-2.0 |
| [AutoPCP multilingual v2 模型卡，附录 G](https://arxiv.org/pdf/2312.05187#page=108)、[Stopes 配置](https://github.com/facebookresearch/stopes/blob/main/stopes/pipelines/bitext/conf/compare_audios/AutoPCP_multilingual_v2.yaml)、[原始压缩包](https://dl.fbaipublicfiles.com/speech_expressivity_evaluation/AutoPCP-multilingual-v2.zip) | 压缩包 `f14c0ee1682d3ac87266e02ed48c8098e4e2b3ead74f30d4104098858df32227` | [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/)，署名及非商业限制，商业用途需另核授权 |
| 配套 [XLSR-53](https://huggingface.co/facebook/wav2vec2-large-xlsr-53) | `c3f9d884181a224a6ac87bf8885c84d1cff3384f` | Apache-2.0 |

三套 LAION 模型卡均标注英语。AutoPCP 模型卡所述有标注语料为英语分别搭配西班牙语、法语、德语、意大利语或普通话，日语和 ASMR 近耳场景的适用性需要另验。评测范围仅限上述本地旧样片，未使用未见集。

运行环境为 Windows、Python 3.12.13、Torch 2.10.0+cu126、Transformers 4.57.6。CUDA 设备为 RTX 4070 Ti SUPER。Taxonomy 使用 NumPy 2.4.6、SoundFile 0.14.0，主项目环境为 NumPy 2.4.4、SoundFile 0.13.1。表内为本机计时，进程并行过，不能将各行相加解释为端到端耗时。

| 任务 | 配置 | 加载秒数 | 推理或计算秒数 | 同配置复跑 |
| --- | --- | ---: | ---: | --- |
| Voice-Taxonomy-57 | CUDA FP32，每批 5，重载两次 | 7.406 / 0.875 | 25.688 / 26.578 | 252 条期望值最大差 0，类别变化 0 |
| Voice Tagging | CUDA FP16，单条贪心解码，带掩码，最多 256 个新 token | 17.998 | 两次共 299.202 | 252 条文本和 token 全部一致 |
| Speech Artifact Detectors | CPU 2 线程，重载两次 | 0.328 / 0.351 | 213.169 / 189.829 | 官方和原长各 2,520 个分数，最大差均为 0 |
| AutoPCP | CPU 4 线程，每批 1，双向平均 | 12.492 | 90.593 / 95.681 | 252 条最大差 0，含 205 条候选、34 个自比参照和 13 个非台词对照 |
| 重复颗粒，辅助基线 | CPU，全部 252 条 | — | 10.783 / 10.255 | 全字段相同 |
| 韵律距离，辅助基线 | CPU，全部 252 条 | — | 11.672 | 只记录一轮 |
| 超长整轨补充 | CPU 2 线程，26 条 | 计入右栏 | 35.908 / 31.811 | 全字段相同 |

## 复核与复跑

仓库根目录下的 `.tmp/asmr-eval/` 保存这次实验的本地证据。`.tmp/` 与 `models/` 不随 Git 分发，仅有源代码时无法恢复听感标签、录音或权重。输入清单中使用本机绝对路径，移动素材后需另建清单。原始清单的 SHA-256 为 `d53b3dbf99e5ce2464002d651a13eb35e9e2ddc6bbad0ed0bdcd7ab487fe5b60`。

| 相对 `.tmp/asmr-eval/` 的路径 | 内容 |
| --- | --- |
| `manifest.json`、`clips/` | 来源、原作时间、选耳、增益、文件与 PCM 摘要、参照 ID 和统一输入 |
| `protocol.json`、`sheets.json`、`anonymous/`、`listening.lock.json`、`key.json` | 预先给出的判据、试听顺序、匿名 WAV、冻结听感、版本映射 |
| `taxonomy/results.json`、`tagging/results.json`、`artifacts/results.json`、`autopcp/results.json` | 四套逐条输出、版本、执行环境和复跑信息 |
| `prosody.json`、`artifacts/repetition.json`、`artifacts/full_windows.json` | 两个辅助基线和长片段补充 |
| `tables/evaluation.json`、`tables/scores.csv` | 模型与封存摘要、汇总统计、252 条逐项记录 |
| `tables/comparisons.csv`、`tables/decisions.csv` | 837 行分组和子集汇总、1,042 行同句判定明细。后者按指标重复列出同一音频对 |

**从封存结果重算统计，生成独立试听页。** 以下 PowerShell 命令在项目根目录执行。先核对封存文件，所有新输出都放在随机命名的复核目录中。`Listen.html` 内嵌音频和已揭示的结果，适用于事后复听。

```powershell
$py = '.\.venv\Scripts\python.exe'
$qpy = '.\.runtimes\qwen_asr\Scripts\python.exe'
$base = (Resolve-Path '.tmp\asmr-eval').Path
$out = Join-Path $PWD ('.tmp\audit-repeat-' + [guid]::NewGuid().ToString('N'))
$seal = (Get-FileHash "$base\listening.lock.json" -Algorithm SHA256).Hash
if ($seal -ne '3e294202fdd67324e9aa0b6dc3047ed60bc0d35e28eb56db8cbc36d875052d94') {
    throw 'Unexpected listening record'
}
& $py -B -m src.asmr_eval.compare --root $base --out "$out\from-archive"
& $py -B scripts\asmr_eval_listen.py --root $base --out "$out\listen"
```

**用本地权重重新推理。** 沿用上一段变量和同一份清单，复用已有的 `models/asmr_eval/{taxonomy,tagging,artifacts,autopcp}`。离线推理依赖已经安装好的两个项目环境。下列命令复制校验所需的封存文件，不会向原目录回写结果。辅助脚本从自身路径寻找项目根目录，请保留示例中的目录层级。

```powershell
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:HF_HUB_DISABLE_TELEMETRY = '1'
$env:TOKENIZERS_PARALLELISM = 'false'
foreach ($name in 'taxonomy','tagging','artifacts','autopcp') {
    New-Item -ItemType Directory -Force -Path "$out\$name" | Out-Null
}
foreach ($file in 'manifest.json','protocol.json','key.json','listening.lock.json','acoustic.py') {
    Copy-Item -LiteralPath "$base\$file" -Destination $out
}
foreach ($file in 'repetition.py','full_windows.py','verify.py') {
    Copy-Item -LiteralPath "$base\artifacts\$file" -Destination "$out\artifacts"
}
$manifest = "$out\manifest.json"
& $qpy -B -m src.asmr_eval.taxonomy --manifest $manifest --output "$out\taxonomy\results.json" --device cuda --batch 5 --repeats 2
& $py -B -m src.asmr_eval.tagging --manifest $manifest --output "$out\tagging\results.json" --device cuda --threads 4 --repeats 2
& $py -B -m src.asmr_eval.artifacts --manifest $manifest --output "$out\artifacts\results.json" --threads 2
& $py -B -m src.asmr_eval.autopcp --manifest $manifest --output "$out\autopcp\results.json" --device cpu --threads 4 --repeats 2
& $py -B "$out\acoustic.py"
& $py -B "$out\artifacts\repetition.py"
& $py -B "$out\artifacts\full_windows.py"
& $py -B "$out\artifacts\verify.py"
& $py -B -m src.asmr_eval.compare --root $out --out "$out\tables"
```

**从 48 kHz 存档重建切窗。** 可选步骤只用于复核音频切片和匿名顺序。`$release` 应含 `studio4` 和 `06-diagnosis` 两个子目录。与原始清单对照 `fingerprint` 和逐项 `pcm_sha256`。输出路径变化会改变清单文件本身的哈希，不能将旧封存记录直接套到新清单。

```powershell
$original = Get-Content "$base\manifest.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$release = (Get-Item -LiteralPath $original.items[0].source).Directory.Parent.Parent.FullName
& $py -B scripts\asmr_eval_set.py --release $release --archive .tmp\speech-only-v2 --out "$out\recut" --seed 791353
$recut = Get-Content "$out\recut\manifest.json" -Raw -Encoding UTF8 | ConvertFrom-Json
if ($original.fingerprint -ne $recut.fingerprint) { throw 'Cut fingerprint changed' }
Compare-Object $original.items $recut.items -Property id,pcm_sha256
```

统计实现见 [compare.py](../src/asmr_eval/compare.py)，主分析使用 `main`，灵敏度分析分别使用 `unique`、`no06`、`zh`、`diagnosis_mix`、`diagnosis_stages` 和 `voice_only_sensitivity`。复核时按指标名和音频 ID 对照数值。结果 JSON 含耗时和命令路径，即使分数完全一致，整个文件的摘要也可能不同。
