"""The two kinds of analysis signal, and the ONE owner of each."""

from __future__ import annotations

from parsecraft.ir import measured_signal, proxy_signal


def test_a_proxy_signal_reports_the_source_size_as_the_text_measure() -> None:
    """The proxy is the byte length — and it says so by leaving the ratio unknown."""
    signal = proxy_signal(1, 4096)
    assert signal.page_number == 1
    assert signal.text_chars == 4096
    assert signal.has_native_text is True
    assert signal.blank is False
    assert signal.replacement_char_ratio is None


def test_a_proxy_signal_of_an_empty_source_is_blank() -> None:
    signal = proxy_signal(1, 0)
    assert signal.has_native_text is False
    assert signal.blank is True
    assert signal.text_chars == 0


def test_a_proxy_signal_counts_the_images_it_was_given() -> None:
    assert proxy_signal(1, 10, image_count=3).image_count == 3


def test_a_measured_signal_counts_characters_not_bytes() -> None:
    """The measurement is the text's length — the unit the field's name says."""
    signal = measured_signal(1, "héllo")
    assert signal.text_chars == 5
    assert signal.has_native_text is True
    assert signal.blank is False


def test_a_measured_signal_of_an_empty_page_is_blank() -> None:
    signal = measured_signal(1, "")
    assert signal.has_native_text is False
    assert signal.blank is True


def test_a_measured_signal_of_a_picture_only_page_is_not_blank() -> None:
    """A page with a picture and no text is not a page with nothing on it."""
    signal = measured_signal(1, "", image_count=1)
    assert signal.blank is False
    assert signal.image_count == 1


def test_a_measured_signal_accepts_the_analyzer_that_knows_better() -> None:
    """A page whose text layer exists but is unusable says so itself."""
    signal = measured_signal(1, "   ", has_native_text=False, blank=True)
    assert signal.has_native_text is False
    assert signal.blank is True
    assert signal.text_chars == 3


def test_a_measured_signal_carries_the_replacement_ratio() -> None:
    signal = measured_signal(1, "a�b", replacement_char_ratio=0.25)
    assert signal.replacement_char_ratio == 0.25
