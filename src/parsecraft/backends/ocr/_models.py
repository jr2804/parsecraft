"""Model inventory for the OCR backends — one source of truth, no heavy imports.

Pinned revisions and licenses verified against the HF API 2026-09-27
(plan model section, external to this repo). Consumed by the light factories
(descriptors) and the heavy impl modules (``from_pretrained`` pins) alike.
"""

from __future__ import annotations

from dataclasses import dataclass

from parsecraft.backends.protocol import (
    GPU_NOT_NEEDED,
    GPU_REQUIRED,
    AssetFilePin,
    BackendCapabilities,
    ModelAssetDescriptor,
    ModelSource,
    RasterEnvelope,
    RasterPoint,
)

#: Shared backend version for the whole OCR family (adapter code, not model).
OCR_BACKEND_VERSION = "0.1.0"


@dataclass(frozen=True, slots=True)
class OcrModelSpec:
    """One OCR backend's five identity facts: name, Hub id, pin, VRAM, extra.

    The loose per-model constants this replaces repeated the same five facts
    apart from the ``*_ASSET`` and ``*_CAPABILITIES`` blocks built from them;
    one record keeps each backend's facts together and both blocks read from it.
    """

    name: str
    model_id: str
    revision: str
    vram_gb: float
    extra: str


OVIS = OcrModelSpec(
    name="ocr-ovis",
    model_id="ATH-MaaS/OvisOCR2",
    revision="1fc9221b7823a371d6e97f92d527cc847e24e107",
    vram_gb=1.0,
    extra="ocr",
)

TELE = OcrModelSpec(
    name="ocr-tele",
    model_id="StarDoc-AI/TeleOCR",
    revision="a61433186527cb53958bf354e34ae673c19cec4b",
    vram_gb=1.2,
    extra="ocr",
)

UNLIMITED = OcrModelSpec(
    name="ocr-unlimited",
    model_id="baidu/Unlimited-OCR",
    revision="07dea832e22aefee32ad281d4b80551282e1c168",
    vram_gb=3.0,
    extra="ocr",
)
#: ``infer_multi()`` batch size: plan default is deliberately small.
UNLIMITED_MAX_PAGES_PER_CALL = 4

QIANFAN = OcrModelSpec(
    name="ocr-qianfan",
    model_id="baidu/Qianfan-OCR",
    revision="623bf5d20d446abdb36606aa4547cd0c18886fe5",
    vram_gb=4.0,
    extra="ocr",
)

#: Pinned 2026-10-30 against the HF revision API (``sha`` == tip, ``gated`` false,
#: created 2026-10-25): 689,356,864 params BF16 (~1.38 GB), ``qwen3_5`` arch,
#: ``library_name transformers`` — the same Qwen3.5 family ovis runs on, so no new
#: runtime enters the graph. Weights carry the modified AI Pubs OpenRAIL-M licence
#: (research/personal/under-cap startups only): this asset is the first consumer of
#: ``requires_user_acceptance`` (ADR-0006 decision 2 still applies — marker-pdf
#: itself stays out of the graph, only the checkpoint is wired).
#: Same daily-use class as ovis (weights ~1.38 GB); pc-6ev benchmarks verify.
#: Own extra (not ``ocr``): adding OpenRAIL-M weights to the Apache-only ``ocr``
#: group would void its all-Apache guarantee (README model table, pc-9gz scope).
SURYA = OcrModelSpec(
    name="ocr-surya",
    model_id="datalab-to/surya-ocr-2.5",
    revision="00c843e9cae45611dca0a6dc2c9bbbf2dadaaed3",
    vram_gb=1.0,
    extra="surya",
)

#: One MIME vocabulary for eligibility (native backends declare MIME too):
#: `RoutingConstraints.formats` carries the source's media type, so extensions
#: here would exclude every OCR backend from PDF/image sources (found while
#: wiring `convert --auto`). Exactly the payloads `_common.count_pages` /
#: `rasterize_page` accept — tiff/webp stay out until the impls handle them.
#: Unified transformers window for all five OCR models (mirrors the `ocr` +
#: `surya` extras in pyproject.toml — pinned equal by tests).
TRANSFORMERS_RANGE = ">=5.17,<6"

OCR_FORMATS: tuple[str, ...] = ("application/pdf", "image/jpeg", "image/png")

OVIS_FILE_PINS: tuple[AssetFilePin, ...] = (
    AssetFilePin(path="chat_template.jinja", sha256="273d8e0e683b885071fb17e08d71e5f2a5ddfb5309756181681de4f5a1822d80", size=7755),
    AssetFilePin(path="config.json", sha256="b90b86f35c8e6925ef74ee04d0e758f0a845c83a42089ad82bbaa948de9b4204", size=2907),
    AssetFilePin(path="merges.txt", sha256="a9d356d7bdf1ef4949e3e748e95b8e10ad9d4e2e838eddc38a0a7b6b94d1db8d", size=3353259),
    AssetFilePin(path="model.safetensors", sha256="9270560288656ece5cb3a6989001afcf5af8d223bceed4a423c33a008861d009", size=1706030496),
    AssetFilePin(path="preprocessor_config.json", sha256="27225450ac9c6529872ee1924fcb0962ff5634834f817040f444118116f4e516", size=390),
    AssetFilePin(path="tokenizer.json", sha256="5f9e4d4901a92b997e463c1f46055088b6cca5ca61a6522d1b9f64c4bb81cb42", size=12807982),
    AssetFilePin(path="tokenizer_config.json", sha256="49e2b6e395f959f077f1e992b338919c0d4a9732fc6e613995e06557f843500c", size=16709),
    AssetFilePin(path="video_preprocessor_config.json", sha256="7768af27c1fafa9cc9011c1dc20067e03f8915e03b63504550e11d5066986d13", size=385),
    AssetFilePin(path="vocab.json", sha256="ce99b4cb2983d118806ce0a8b777a35b093e2000a503ebde25853284c9dfa003", size=6722759),
)

OVIS_ASSET = ModelAssetDescriptor(
    model_id=OVIS.model_id,
    model_revision=OVIS.revision,
    model_license="apache-2.0",
    code_license="MIT",
    asset_license="apache-2.0",
    requires_user_acceptance=False,
    source_urls=[
        "https://huggingface.co/ATH-MaaS/OvisOCR2",
        "https://huggingface.co/Qwen/Qwen3.5-0.8B",
        "https://arxiv.org/abs/2607.13639",
    ],
    size_bytes=None,
    quantization=None,
    estimated_vram_gb=OVIS.vram_gb,
    file_pins=OVIS_FILE_PINS,
)

TELE_FILE_PINS: tuple[AssetFilePin, ...] = (
    AssetFilePin(path="added_tokens.json", sha256="58b54bbe36fc752f79a24a271ef66a0a0830054b4dfad94bde757d851968060b", size=605),
    AssetFilePin(path="chat_template.jinja", sha256="a0bc6f6fc7a29a80017a433e8f03a1cc1236e838a944a2d034295a60c4f2fddb", size=1017),
    AssetFilePin(path="config.json", sha256="92c5e15f1768dcb54bceae170043fbfefd248508159700b2179824b88c33ae75", size=3516),
    AssetFilePin(path="generation_config.json", sha256="50867494bddf9ddc8e289e6214be5a2263e68f16c127a3652c6eb9f17990e5d9", size=244),
    AssetFilePin(path="merges.txt", sha256="8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5", size=1671853),
    AssetFilePin(path="model.safetensors", sha256="9817b18041bd96403f75e38a33b28ed0cd5fb2641f67eead673afabd3c408109", size=2830223488),
    AssetFilePin(path="modeling_naviocr.py", sha256="7adac1cc17009f9f1b8e0c58284d7c0b9989a590f017b9e5964cc42270207922", size=84057),
    AssetFilePin(path="preprocessor_config.json", sha256="f2058c716eef96ccaed1cc1e2d0c08306b62586d535b28d9d08e691b2fab7ca0", size=350),
    AssetFilePin(path="special_tokens_map.json", sha256="76862e765266b85aa9459767e33cbaf13970f327a0e88d1c65846c2ddd3a1ecd", size=613),
    AssetFilePin(path="tokenizer.json", sha256="9c5ae00e602b8860cbd784ba82a8aa14e8feecec692e7076590d014d7b7fdafa", size=11421896),
    AssetFilePin(path="tokenizer_config.json", sha256="e04be4dd17e9f661bc487ba848a37f66a8f1adf2eef412f5d4ecb40cab4d39e7", size=4730),
    AssetFilePin(path="video_preprocessor_config.json", sha256="15bb7c2f2bc95fe9cc3749a4b287872b4886a15e9fcf550a4122a46ae26150bd", size=913),
    AssetFilePin(path="vocab.json", sha256="ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910", size=2776833),
)

TELE_ASSET = ModelAssetDescriptor(
    model_id=TELE.model_id,
    model_revision=TELE.revision,
    model_license="apache-2.0",
    code_license="MIT",
    asset_license="apache-2.0",
    requires_user_acceptance=False,
    source_urls=[
        "https://huggingface.co/StarDoc-AI/TeleOCR",
        "https://github.com/caipeng328/TeleOCR",
        "https://arxiv.org/abs/2608.12898",
    ],
    size_bytes=None,
    quantization=None,
    estimated_vram_gb=TELE.vram_gb,
    file_pins=TELE_FILE_PINS,
)

UNLIMITED_FILE_PINS: tuple[AssetFilePin, ...] = (
    AssetFilePin(path="config.json", sha256="27246d03fd670904ec9601b1cb0861fbb79ec076830771daa8d943d6229946f9", size=2881),
    AssetFilePin(path="configuration_deepseek_v2.py", sha256="b8470dd616ba8745fce6e27b093aef73a098863cc891b2477dcf9326a36000f7", size=10720),
    AssetFilePin(path="conversation.py", sha256="ec7b6ce89bcda643de1f43269ffa66a7b2e65dc3ed30e427958f776546b4ba03", size=9253),
    AssetFilePin(path="deepencoder.py", sha256="0ae2fb6d1e5ae8cf100fc32f854830acd08c821a0a1f23a94a76588c222ddcf2", size=38008),
    AssetFilePin(path="model-00001-of-000001.safetensors", sha256="2bc48a7a110061ea58fff65d3169367eebe3aee371ca6968dc2219c1b2855fc6", size=6672547120),
    AssetFilePin(path="model.safetensors.index.json", sha256="354be1f2dcfb72ebb385e25465522ce5413a77c36f3b35fec088a3162a11af99", size=257611),
    AssetFilePin(path="modeling_deepseekv2.py", sha256="74e36e6bd0ba7bc565ef76464a99baa8e6bccb710ae9c1007b54ac30b855fa4c", size=90162),
    AssetFilePin(path="modeling_unlimitedocr.py", sha256="268bdcbe12cf37bf5a2debb53faf542e56570958a5d9f3314aab3cab2cf6cb48", size=53431),
    AssetFilePin(path="processor_config.json", sha256="92588cffb1d7032ec83d0a06c3a5171b41df5cbf432d68765441139a57899328", size=466),
    AssetFilePin(path="special_tokens_map.json", sha256="ab4bd57ce17d62e39e0a39e739de1e407484f090f0b2c7e391312bca7a5b061a", size=801),
    AssetFilePin(path="tokenizer.json", sha256="a02f8fd5228c90256bb4f6554c34a579d48f909e5beb232dc4afad870b55a8b4", size=9979544),
    AssetFilePin(path="tokenizer_config.json", sha256="a0cbe8464049da1f891b7a12676de06af4cb54c130995d42f71adc1c30c6e9f3", size=165938),
)

UNLIMITED_ASSET = ModelAssetDescriptor(
    model_id=UNLIMITED.model_id,
    model_revision=UNLIMITED.revision,
    model_license="MIT",
    code_license="MIT",
    asset_license="MIT",
    requires_user_acceptance=False,
    source_urls=[
        "https://huggingface.co/baidu/Unlimited-OCR",
        "https://github.com/baidu/Unlimited-OCR",
        "https://arxiv.org/abs/2606.23050",
    ],
    size_bytes=None,
    quantization=None,
    estimated_vram_gb=UNLIMITED.vram_gb,
    file_pins=UNLIMITED_FILE_PINS,
)

QIANFAN_FILE_PINS: tuple[AssetFilePin, ...] = (
    AssetFilePin(path="added_tokens.json", sha256="df52ebcc0d08ca9d9110a6e323b7a6ed4478aff1a4c23b08fa2823737731bf0c", size=26115),
    AssetFilePin(path="chat_template.jinja", sha256="645f5920e77aaad66fa68e2744728ef3f75f982265c399cf8439a48ac776e2be", size=3592),
    AssetFilePin(path="config.json", sha256="038026e7011e3a575c29f8c5c2cbaa151ab329a2c59461c8f1b51bd5f43a4a1b", size=1983),
    AssetFilePin(path="generation_config.json", sha256="b17e2c6813e1f5e4de267a4c7697b46f69ba7ba95643c8253ad671fab7d7271c", size=121),
    AssetFilePin(path="merges.txt", sha256="8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5", size=1671853),
    AssetFilePin(path="model-00001-of-00002.safetensors", sha256="e2a59915dd6a1c51ccb11be3addf4585fcf0840ac4f63f8e9fb629db58f8db6e", size=4979120456),
    AssetFilePin(path="model-00002-of-00002.safetensors", sha256="96805d61fbb9523fd27a09ab40451d04da09e9ba4b102341eac0184d8f82a0b1", size=4503788440),
    AssetFilePin(path="model.safetensors.index.json", sha256="8ac669bb58b00ff50fcae251c0002e0a2aaefbe7f1e90523d9af1c21807f0242", size=68445),
    AssetFilePin(path="preprocessor_config.json", sha256="4b47e61791af154ba0f46b332c97a3077b44e30443b7a2297394da012a52fb7e", size=662),
    AssetFilePin(path="processor_config.json", sha256="d5665e6cc31622020ed730196f9b7ddca6ab047f6e3501ea7ac8cd760ccae971", size=179),
    AssetFilePin(path="special_tokens_map.json", sha256="98e23555b0863690619b0414d458b4bc5f8c2f431c3492e22a6d2f15dcd46053", size=1314),
    AssetFilePin(path="tokenizer.json", sha256="29d2b7ab0e0ecc235df0d7d87fc3ac9b90826605e42117898c653e436c97fd03", size=11615171),
    AssetFilePin(path="tokenizer_config.json", sha256="65b1f6f2889a2485db34117e167a21e06f4a0b80fb7c1d4f59342a794c95876a", size=187656),
    AssetFilePin(path="video_preprocessor_config.json", sha256="b7f9c784a27f30ddb3fc78fca353ab6ce982c2a263b702e2547302e8c1e0087a", size=1345),
    AssetFilePin(path="vocab.json", sha256="ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910", size=2776833),
)

QIANFAN_ASSET = ModelAssetDescriptor(
    model_id=QIANFAN.model_id,
    model_revision=QIANFAN.revision,
    model_license="apache-2.0",
    code_license="MIT",
    asset_license="apache-2.0",
    requires_user_acceptance=False,
    source_urls=[
        "https://huggingface.co/baidu/Qianfan-OCR",
        "https://github.com/baidubce/Qianfan-VL",
        "https://arxiv.org/abs/2603.13398",
    ],
    size_bytes=None,
    quantization=None,
    estimated_vram_gb=QIANFAN.vram_gb,
    file_pins=QIANFAN_FILE_PINS,
)

SURYA_FILE_PINS: tuple[AssetFilePin, ...] = (
    AssetFilePin(path="chat_template.jinja", sha256="86f17a85672e7f367b5e6c6de6f67f53ede0fba4abb3d67c583a6ef647c1aa85", size=2872),
    AssetFilePin(path="config.json", sha256="37b7e37ff4ca2e6ec7c67e2808b61274c0d08aeef80bb03349637743ae7db2ec", size=2695),
    AssetFilePin(path="generation_config.json", sha256="b3bb9900f84f37fe8686fdb70f3a435d30ea89076810b5332b70fd21edde81e4", size=132),
    AssetFilePin(path="model.safetensors", sha256="6940baca2d16a20b15b7302cac7253246c78c95469920fcdb064963f48b5cb17", size=1378772208),
    AssetFilePin(path="preprocessor_config.json", sha256="27225450ac9c6529872ee1924fcb0962ff5634834f817040f444118116f4e516", size=390),
    AssetFilePin(path="processor_config.json", sha256="d89ef49ce9cd37fbf510158e13c1ef063d9286411c1ec9049932dbe0487143b1", size=1191),
    AssetFilePin(path="tokenizer.json", sha256="49753fd82a5800f975d18d301203450d42f1a46c2b0247343c93239f122684c1", size=4228747),
    AssetFilePin(path="tokenizer_config.json", sha256="273af4267d997926aea04103971a6f317c16c503f2ef924150f83ed0eb3bdcfd", size=775),
    AssetFilePin(path="video_preprocessor_config.json", sha256="7768af27c1fafa9cc9011c1dc20067e03f8915e03b63504550e11d5066986d13", size=385),
)

SURYA_ASSET = ModelAssetDescriptor(
    model_id=SURYA.model_id,
    model_revision=SURYA.revision,
    model_license="OpenRAIL-M",
    code_license="Apache-2.0",
    asset_license="OpenRAIL-M",
    requires_user_acceptance=True,
    source_urls=[
        "https://huggingface.co/datalab-to/surya-ocr-2.5",
        "https://github.com/datalab-to/surya",
    ],
    size_bytes=None,
    quantization=None,
    estimated_vram_gb=SURYA.vram_gb,
    file_pins=SURYA_FILE_PINS,
)


#: The constructor option keys the OCR family accepts (pc-23b). ``runtime``
#: selects the inference runtime; the key set is a DECLARATION, so an option
#: the backend does not know is an error instead of a silent no-op. The names
#: live here, in the light capabilities module, and the adapter reads them
#: from here — one owner, no drift.
RUNTIME_OPTION = "runtime"
OCR_OPTION_KEYS: tuple[str, ...] = (RUNTIME_OPTION,)
#: The long-horizon backend additionally accepts a per-call page ceiling.
MAX_PAGES_OPTION = "max_pages_per_call"
UNLIMITED_OPTION_KEYS: tuple[str, ...] = (*OCR_OPTION_KEYS, MAX_PAGES_OPTION)


# ── the measured raster envelope (pc-da0) ────────────────────────────────────

#: The card every point below was measured on: an RTX 2070 with 8.00 GiB
#: reported by ``nvidia-smi`` ("GPU 0 has a total capacity of 8.00 GiB" in the
#: run's own failure messages).
MEASURED_VRAM_GB = 8.0

#: The raster AREA of one corpus page, in pixels at the shipped
#: :data:`~parsecraft.backends.ocr._common.RASTER_DPI` (300).
#:
#: A US Letter page is 612×792 pt, which the raster engine renders as
#: 2550×3301 px = 8 417 550 px. An A4 page is 595.28×841.89 pt, which renders
#: as 2480–2481×3508–3509 px ≈ 8.70 Mpx.
#:
#: The declared numbers are rounded to a 10 000 px step, and in the direction
#: that is safe for their role: a CONVERTED point rounds UP (the page it
#: measured stays admissible — a page a tenth of a percent larger is far
#: inside the model's own grid rounding), a FAILED point rounds DOWN (the page
#: it died on stays refused). The exact pixel count of a page depends on the
#: PDF's own MediaBox, which the corpus documents are not free to pin down.
A4_AT_300_DPI_CONVERTED = 8_710_000
LETTER_AT_300_DPI_CONVERTED = 8_420_000
A4_AT_150_DPI_CONVERTED = 2_180_000
A4_AT_300_DPI_FAILED = 8_700_000
LETTER_AT_300_DPI_FAILED = 8_410_000
A4_AT_200_DPI_FAILED = 3_860_000

#: TeleOCR on the 8.00 GiB card: the corpus A4 page converts at 150 dpi (351 s
#: at 100 dpi, 408 s at 150 dpi) and dies at 200 dpi ("Tried to allocate
#: 5.86 GiB") and at the shipped 300 dpi ("Tried to allocate 118.03 GiB").
#: The 150 dpi point is what bounds the pages this backend may be given: the
#: gap between 150 and 200 dpi is unmeasured, and the admission rule refuses
#: inside a gap rather than guessing which side of it a page falls on.
TELE_ENVELOPE = RasterEnvelope(
    points=(
        RasterPoint(vram_gb=MEASURED_VRAM_GB, pixels=A4_AT_150_DPI_CONVERTED, converted=True),
        RasterPoint(vram_gb=MEASURED_VRAM_GB, pixels=A4_AT_200_DPI_FAILED, converted=False),
        RasterPoint(vram_gb=MEASURED_VRAM_GB, pixels=A4_AT_300_DPI_FAILED, converted=False),
    )
)

#: OvisOCR2 and Surya on the same card and the same pages: both die on the
#: first allocation of the run ("Tried to allocate 52.66 GiB" on an A4 page,
#: 48.56 GiB on a Letter page). Neither has a measured CONVERSION on this
#: card, so the envelope states the failure only: pages that big are refused,
#: and smaller pages keep today's behaviour.
OVIS_ENVELOPE = RasterEnvelope(
    points=(
        RasterPoint(vram_gb=MEASURED_VRAM_GB, pixels=LETTER_AT_300_DPI_FAILED, converted=False),
        RasterPoint(vram_gb=MEASURED_VRAM_GB, pixels=A4_AT_300_DPI_FAILED, converted=False),
    )
)

#: Qianfan is the one model that finished the corpus at the shipped
#: resolution on this card (two pages per fixture, 689–939 s), so its envelope
#: is a CONVERTED point at the A4 area — the pages it is given may be as large
#: as the ones it is measured to convert.
QIANFAN_ENVELOPE = RasterEnvelope(
    points=(
        RasterPoint(vram_gb=MEASURED_VRAM_GB, pixels=A4_AT_300_DPI_CONVERTED, converted=True),
        RasterPoint(vram_gb=MEASURED_VRAM_GB, pixels=LETTER_AT_300_DPI_CONVERTED, converted=True),
    )
)

#: Unlimited-OCR has NO envelope: on this card it did not run out of memory,
#: it failed to produce page segments ("infer_multi returned 0 page segments")
#: and then failed on an offloaded weight ("Cannot copy out of meta tensor").
#: That is not a measurement of what a page costs, so it is not declared as
#: one.


def ocr_capabilities(
    *,
    asset: ModelAssetDescriptor | None,
    optional_dependency_group: str | None,
    convert_extra: str | None = None,
    gpu_requirement: float = GPU_REQUIRED,
    supports_multi_page: bool,
    estimated_vram_gb: float | None,
    languages: tuple[str, ...] = (),
    supported_formats: tuple[str, ...] = OCR_FORMATS,
    required_engine: str | None = None,
    accepted_options: tuple[str, ...] = OCR_OPTION_KEYS,
    raster_envelope: RasterEnvelope | None = None,
) -> BackendCapabilities:
    """Build the capability record shared by a factory descriptor and its backend.

    ``gpu_requirement`` defaults to :data:`GPU_REQUIRED`: a multi-billion-
    parameter VLM generating token-by-token on a CPU is not a slow conversion
    but an unusable one (measured: a 9.5 GB model loading into RAM), so these
    backends stay out of a plan without a usable GPU. ``languages`` is declared
    only for narrow card claims: cards saying "multilingual" (or nothing) stay
    language-agnostic on purpose — an empty tuple is never excluded by a
    language request, which is the fail-safe direction for set-membership
    eligibility.

    ``asset``/``optional_dependency_group``/``estimated_vram_gb`` are optional
    because a **base** backend declares none of them: it lives in the default
    install, so it has no extra to gate on and no weights to place on a GPU.
    ``required_engine`` is the ADR-0008 decision 13 seam for an external binary.

    ``raster_envelope`` is the MEASURED half of the resource story (pc-da0):
    what a page costs to push through the model, as the pages a backend
    converted and the pages it died on. Without it the declared VRAM says how
    big the weights are and nothing about what a page costs.
    """
    return BackendCapabilities(
        supported_formats=list(supported_formats),
        supports_page_ranges=True,
        supports_multi_page=supports_multi_page,
        gpu_requirement=gpu_requirement,
        estimated_vram_gb=estimated_vram_gb,
        raster_envelope=raster_envelope,
        optional_dependency_group=optional_dependency_group,
        convert_extra=convert_extra,
        model_asset=asset,
        languages=languages,
        required_engine=required_engine,
        accepted_options=accepted_options,
    )


OVIS_CAPABILITIES = ocr_capabilities(
    asset=OVIS_ASSET,
    optional_dependency_group=OVIS.extra,
    convert_extra=OVIS.extra,
    supports_multi_page=False,
    estimated_vram_gb=OVIS.vram_gb,
    raster_envelope=OVIS_ENVELOPE,
)

TELE_CAPABILITIES = ocr_capabilities(
    asset=TELE_ASSET,
    optional_dependency_group=TELE.extra,
    convert_extra=TELE.extra,
    supports_multi_page=False,
    estimated_vram_gb=TELE.vram_gb,
    raster_envelope=TELE_ENVELOPE,
    # TeleOCR's HF card declares exactly zh + en (cardData.language, 2026-09-27):
    languages=("zh", "en"),
)

UNLIMITED_CAPABILITIES = ocr_capabilities(
    asset=UNLIMITED_ASSET,
    optional_dependency_group=UNLIMITED.extra,
    convert_extra=UNLIMITED.extra,
    supports_multi_page=True,
    estimated_vram_gb=UNLIMITED.vram_gb,
    accepted_options=UNLIMITED_OPTION_KEYS,
)

QIANFAN_CAPABILITIES = ocr_capabilities(
    asset=QIANFAN_ASSET,
    optional_dependency_group=QIANFAN.extra,
    convert_extra=QIANFAN.extra,
    supports_multi_page=False,
    estimated_vram_gb=QIANFAN.vram_gb,
    raster_envelope=QIANFAN_ENVELOPE,
)

SURYA_CAPABILITIES = ocr_capabilities(
    asset=SURYA_ASSET,
    optional_dependency_group=SURYA.extra,
    convert_extra=SURYA.extra,
    supports_multi_page=False,
    estimated_vram_gb=SURYA.vram_gb,
    # The same measurements as ovis: the two share a vision tower and the
    # same allocation size in the run (52.66 GiB on an A4 page).
    raster_envelope=OVIS_ENVELOPE,
    # Surya 2.5's card reports 91 languages (74.9% overall pass rate, 2026-10-25):
    # a "multilingual" card stays language-agnostic on purpose — an empty tuple is
    # never excluded by a language request, the fail-safe direction (see the
    # ``languages`` contract on :func:`ocr_capabilities`).
)

# ── tesseract: the base-install OCR backend (ADR-0008) ──────────────────────

TESSERACT_NAME = "ocr-tesseract"
#: The OS package this backend drives. It is a binary, not a wheel, so no
#: interpreter cell can fail on it (ADR-0008 decision 1) and no extra is
#: declared — the backend is in the default install.
TESSERACT_ENGINE = "tesseract"
#: Env override honoured verbatim by discovery, and the same variable the
#: environment probe treats as a declaration (ADR-0008 decision 2).
TESSERACT_ENV = "PARSECRAFT_TESSERACT"
#: Traineddata languages this backend asks the engine for. ``equ`` (formula) is
#: shipped with the pulled set but NOT requested by default: its recognition is
#: weak enough that stating it here would promise an accuracy we do not have
#: (decision 7). ``deu`` is declared alongside ``eng`` because a German corpus is
#: a first-class case, not a nice-to-have.
TESSERACT_LANGUAGES: tuple[str, ...] = ("eng", "deu")
#: Tesseract reads TIFF natively (Leptonica), so this backend declares it; the
#: VLM backends do not, and a declared format stays a per-backend claim.
TESSERACT_FORMATS: tuple[str, ...] = (*OCR_FORMATS, "image/tiff")

# ── tessdata: the pulled asset (ADR-0008 decision 3) ─────────────────────────

TESSDATA_MODEL_ID = "tesseract-ocr/tessdata_fast"
#: An IMMUTABLE commit, never ``main``: the asset machinery pins a revision, so a
#: branch name would let the pinned bytes move under a verified hash. Resolved
#: from the GitHub API and hashed from the actual files on 2026-10-09 — the
#: blob SHAs the API reports are git-object hashes, not content hashes.
TESSDATA_REVISION = "87416418657359cb625c412a48b6e1d6d41c29bd"
#: ``eng``/``deu`` are what the backend requests; ``osd`` ships with the pulled
#: set because orientation detection is part of a usable install, and ``equ``
#: because decision 7 puts formula support in the pulled set even though v1
#: never selects it automatically.
TESSDATA_FILES: tuple[str, ...] = ("eng", "deu", "equ", "osd")
_TESSDATA_SUFFIX = ".traineddata"

TESSDATA_FILE_PINS: tuple[AssetFilePin, ...] = (
    AssetFilePin(path="eng.traineddata", sha256="7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2", size=4113088),
    AssetFilePin(path="deu.traineddata", sha256="19d219bbb6672c869d20a9636c6816a81eb9a71796cb93ebe0cb1530e2cdb22d", size=1525436),
    AssetFilePin(path="equ.traineddata", sha256="8f660323d8a7b7a0e8d2fae1a3439e6e470222bfbb990b2ab7fe9e1fb4791c0b", size=2251950),
    AssetFilePin(path="osd.traineddata", sha256="9cf5d576fcc47564f11265841e5ca839001e7e6f38ff7f7aacf46d15a96b00ff", size=10562727),
)
#: Sum of the pinned sizes, so the disk-space gate can refuse before downloading.
TESSDATA_TOTAL_BYTES = 18453201

#: The pulled tessdata. NOT declared as ``capabilities.model_asset`` — see the
#: comment on :data:`TESSERACT_CAPABILITIES`.
TESSERACT_ASSET = ModelAssetDescriptor(
    model_id=TESSDATA_MODEL_ID,
    model_revision=TESSDATA_REVISION,
    model_license="apache-2.0",
    code_license="apache-2.0",
    asset_license="apache-2.0",
    requires_user_acceptance=False,
    source_urls=[
        "https://github.com/tesseract-ocr/tessdata_fast",
        f"https://github.com/tesseract-ocr/tessdata_fast/tree/{TESSDATA_REVISION}",
    ],
    size_bytes=TESSDATA_TOTAL_BYTES,
    quantization=None,
    estimated_vram_gb=None,
    file_pins=TESSDATA_FILE_PINS,
    # Not a mirror: the Hub copy of tessdata_fast has no `equ`, which would
    # silently void decision 7 (ADR-0008 decision 11).
    model_source=ModelSource.GITHUB,
)

TESSERACT_CAPABILITIES = ocr_capabilities(
    # ``asset`` is None ON PURPOSE even though the backend pulls tessdata
    # (:data:`TESSERACT_ASSET`). Declaring it would make ``is_hard_eligible`` drop
    # this backend whenever ``constraints.offline`` holds — and offline DEFAULTS
    # to True at the library level, so every embedder that did not explicitly
    # declare online would lose the base OCR path entirely. That is the opposite
    # of what decision 1 exists for. The cost is real and is accepted knowingly:
    # the CLI model catalogue is driven by ``capabilities.model_asset``, so this
    # asset is absent from ``parsecraft models list`` and unaddressable by
    # ``models install/remove <name>``. Refining the offline rule to exclude only
    # ASSETS rather than asset-carrying backends would fix this and the same
    # false exclusion for every already-cached model backend; that is a separate
    # decision (ADR-0008 option C), not this bead's to make.
    asset=None,
    optional_dependency_group=None,
    gpu_requirement=GPU_NOT_NEEDED,
    supports_multi_page=True,
    estimated_vram_gb=None,
    languages=TESSERACT_LANGUAGES,
    # The engine backend takes no constructor option: the tessdata language set
    # is declared, not settable (pc-23b).
    accepted_options=(),
    supported_formats=TESSERACT_FORMATS,
    required_engine=TESSERACT_ENGINE,
)
