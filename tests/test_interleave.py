"""Tests for core interleaving logic."""

from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
)

from duplexer.interleave import (
    DuplexError,
    InvalidPageCountError,
    interleave_duplex,
)


def extract_page_labels(pdf_path: Path) -> list[str]:
    """
    Extract text labels from PDF pages for testing.

    Note: This is a simplified extractor. In real tests with reportlab PDFs,
    we just verify page count and order.
    """
    reader = PdfReader(pdf_path)
    return [f"Page{i + 1}" for i in range(len(reader.pages))]


def test_interleave_even_pages_reverse(sample_duplex_pdf, tmp_path):
    """Test interleaving with even pages and reversed backs."""
    output = tmp_path / "output.pdf"

    interleave_duplex(sample_duplex_pdf, output, reverse_backs=True, insert_blank_lastback=False)

    assert output.exists()
    reader = PdfReader(output)
    assert len(reader.pages) == 6

    # Original: F1, F2, F3, B3, B2, B1
    # Expected output: F1, B1, F2, B2, F3, B3
    # We can't easily extract text, but we can verify page count


def test_interleave_even_pages_no_reverse(even_no_reverse_pdf, tmp_path):
    """Test interleaving with backs not reversed."""
    output = tmp_path / "output.pdf"

    interleave_duplex(
        even_no_reverse_pdf,
        output,
        reverse_backs=False,
        insert_blank_lastback=False,
    )

    assert output.exists()
    reader = PdfReader(output)
    assert len(reader.pages) == 4

    # Original: F1, F2, B1, B2
    # Expected output: F1, B1, F2, B2


def test_interleave_odd_pages_with_blank(odd_page_pdf, tmp_path):
    """Test odd page count with blank insertion."""
    output = tmp_path / "output.pdf"

    interleave_duplex(odd_page_pdf, output, reverse_backs=True, insert_blank_lastback=True)

    assert output.exists()
    reader = PdfReader(output)

    # Original: 5 pages -> should become 6 with blank
    assert len(reader.pages) == 6


def test_interleave_odd_pages_without_blank(odd_page_pdf, tmp_path):
    """Test odd page count without blank insertion raises error."""
    output = tmp_path / "output.pdf"

    with pytest.raises(InvalidPageCountError, match="Page count .* is odd"):
        interleave_duplex(
            odd_page_pdf,
            output,
            reverse_backs=True,
            insert_blank_lastback=False,
        )


def test_interleave_nonexistent_input(tmp_path):
    """A missing input is a DuplexError, not an unexpected error."""
    with pytest.raises(DuplexError, match="Failed to read PDF"):
        interleave_duplex(tmp_path / "doesnotexist.pdf", tmp_path / "output.pdf")


def test_interleave_invalid_input(tmp_path):
    """A file that isn't a PDF is a DuplexError."""
    invalid = tmp_path / "notapdf.pdf"
    invalid.write_text("This is not a PDF")

    with pytest.raises(DuplexError, match="Failed to read PDF"):
        interleave_duplex(invalid, tmp_path / "output.pdf")


def test_interleave_broken_page_tree(broken_page_tree_pdf, tmp_path):
    """pypdf reads the page tree lazily; a damaged one is still a DuplexError."""
    with pytest.raises(DuplexError, match="Failed to read PDF"):
        interleave_duplex(broken_page_tree_pdf, tmp_path / "output.pdf")


def drawing(xobject: PdfObject) -> DictionaryObject:
    """Return the resources of a page or form that draws `xobject`."""
    xobjects = DictionaryObject({NameObject("/Im0"): xobject})
    return DictionaryObject({NameObject("/XObject"): xobjects})


def scan_with_images() -> tuple[PdfWriter, list[dict[str, IndirectObject]]]:
    """Return a scan of 4 pages, each drawing an image inside a form, and each page's objects."""
    writer = PdfWriter()
    objects = []
    for _ in range(4):
        page = writer.add_blank_page(width=612, height=792)
        assert page.indirect_reference is not None
        contents = writer._add_object(StreamObject())
        image = writer._add_object(StreamObject())
        form = StreamObject()
        form[NameObject("/Resources")] = drawing(image)
        form_reference = writer._add_object(form)
        page[NameObject("/Contents")] = ArrayObject([contents])
        page[NameObject("/Resources")] = drawing(form_reference)
        objects.append(
            {
                "page": page.indirect_reference,
                "contents": contents,
                "form": form_reference,
                "image": image,
            }
        )
    return writer, objects


def write_without(writer: PdfWriter, lost: IndirectObject, path: Path) -> None:
    """Write the PDF, then overwrite the header of the object `lost`, as damage to the file does."""
    writer.write(path)
    header = f"\n{lost.idnum} 0 obj".encode()
    data = path.read_bytes()
    assert data.count(header) == 1
    path.write_bytes(data.replace(header, b"\n" + b"\0" * (len(header) - 1)))


def test_interleave_accepts_an_intact_scan_with_images(tmp_path):
    """The check for damage finds nothing in the PDF that the tests below damage."""
    writer, _ = scan_with_images()
    writer.write(tmp_path / "scan.pdf")

    interleave_duplex(tmp_path / "scan.pdf", tmp_path / "output.pdf")

    assert len(PdfReader(tmp_path / "output.pdf").pages) == 4


@pytest.mark.parametrize("indirect_count", [False, True])
def test_interleave_rejects_a_scan_with_a_lost_page(tmp_path, indirect_count):
    """Leaving the page out would pair the other fronts and backs wrongly."""
    writer, objects = scan_with_images()
    if indirect_count:
        page_tree = writer.root_object["/Pages"]
        assert isinstance(page_tree, DictionaryObject)
        page_tree[NameObject("/Count")] = writer._add_object(NumberObject(4))
    write_without(writer, objects[2]["page"], tmp_path / "scan.pdf")

    with pytest.raises(DuplexError, match="only 3 of its 4 pages can be read"):
        interleave_duplex(tmp_path / "scan.pdf", tmp_path / "output.pdf")

    assert not (tmp_path / "output.pdf").exists()


@pytest.mark.parametrize("part", ["contents", "form", "image"])
def test_interleave_rejects_a_scan_with_lost_page_content(tmp_path, part):
    """The page would come out blank, though the scan had something on it."""
    writer, objects = scan_with_images()
    lost = objects[2][part]
    write_without(writer, lost, tmp_path / "scan.pdf")

    with pytest.raises(
        DuplexError, match=rf"page 3 is incomplete \(object {lost.idnum} is missing"
    ):
        interleave_duplex(tmp_path / "scan.pdf", tmp_path / "output.pdf")

    assert not (tmp_path / "output.pdf").exists()


def test_interleave_accepts_harmless_oddities(tmp_path):
    """Sloppy but complete PDFs are no damage: they must not end up in the failed folder."""
    writer, objects = scan_with_images()
    page_tree = writer.root_object["/Pages"]
    assert isinstance(page_tree, DictionaryObject)
    page_tree[NameObject("/Count")] = NumberObject(1)  # too low
    first, second, third, _ = writer.pages
    first[NameObject("/Contents")] = NullObject()  # an empty page
    del second["/Resources"]
    third[NameObject("/Annots")] = IndirectObject(999, 0, writer)  # not part of the scan itself
    form = objects[2]["form"].get_object()
    assert isinstance(form, StreamObject)
    form[NameObject("/Resources")] = drawing(objects[2]["form"])  # draws itself
    writer.write(tmp_path / "scan.pdf")

    interleave_duplex(tmp_path / "scan.pdf", tmp_path / "output.pdf")

    assert len(PdfReader(tmp_path / "output.pdf").pages) == 4


def test_interleave_zero_pages(zero_page_pdf, tmp_path):
    """A PDF without pages is rejected instead of producing an empty output."""
    output = tmp_path / "output.pdf"

    with pytest.raises(DuplexError, match="no pages"):
        interleave_duplex(zero_page_pdf, output)

    assert not output.exists()


def test_interleave_preserves_page_size(sample_duplex_pdf, tmp_path):
    """Test that output preserves input page sizes."""
    output = tmp_path / "output.pdf"

    interleave_duplex(sample_duplex_pdf, output, reverse_backs=True, insert_blank_lastback=False)

    input_reader = PdfReader(sample_duplex_pdf)
    output_reader = PdfReader(output)

    # Check that page dimensions are preserved
    for i in range(len(output_reader.pages)):
        output_page = output_reader.pages[i]
        # All input pages should have same size in our test PDFs
        input_page = input_reader.pages[0]
        assert float(output_page.mediabox.width) == pytest.approx(float(input_page.mediabox.width))
        assert float(output_page.mediabox.height) == pytest.approx(
            float(input_page.mediabox.height)
        )


def test_interleave_two_pages(tmp_path):
    """Test minimal case: 2 pages."""
    from conftest import create_test_pdf

    input_pdf = tmp_path / "input.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    output = tmp_path / "output.pdf"
    interleave_duplex(input_pdf, output, reverse_backs=True, insert_blank_lastback=False)

    reader = PdfReader(output)
    assert len(reader.pages) == 2


def test_metadata_preservation(tmp_path):
    """Test that PDF metadata is preserved during interleaving."""
    from pypdf import PdfWriter

    # Create a PDF with metadata
    input_pdf = tmp_path / "with_metadata.pdf"
    writer = PdfWriter()

    # Add some pages
    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)

    # Add metadata
    writer.add_metadata(
        {
            "/Title": "Test Document",
            "/Author": "Test Author",
            "/Subject": "Test Subject",
            "/Creator": "Test Creator",
        }
    )

    with open(input_pdf, "wb") as f:
        writer.write(f)

    # Interleave the PDF
    output_pdf = tmp_path / "output.pdf"
    interleave_duplex(
        input_pdf,
        output_pdf,
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Check metadata was preserved
    output_reader = PdfReader(output_pdf)
    assert output_reader.metadata is not None
    assert output_reader.metadata.get("/Title") == "Test Document"
    assert output_reader.metadata.get("/Author") == "Test Author"
    assert output_reader.metadata.get("/Subject") == "Test Subject"
    assert output_reader.metadata.get("/Creator") == "Test Creator"


def test_metadata_preservation_partial(tmp_path):
    """Test metadata preservation when only some fields are present."""
    from pypdf import PdfWriter

    # Create a PDF with partial metadata
    input_pdf = tmp_path / "partial_metadata.pdf"
    writer = PdfWriter()

    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)

    # Only add title and author
    writer.add_metadata(
        {
            "/Title": "Partial Document",
            "/Author": "Partial Author",
        }
    )

    with open(input_pdf, "wb") as f:
        writer.write(f)

    # Interleave the PDF
    output_pdf = tmp_path / "output.pdf"
    interleave_duplex(
        input_pdf,
        output_pdf,
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Check only present metadata was preserved
    output_reader = PdfReader(output_pdf)
    assert output_reader.metadata is not None
    assert output_reader.metadata.get("/Title") == "Partial Document"
    assert output_reader.metadata.get("/Author") == "Partial Author"
    # Subject and Creator should not be present
    assert output_reader.metadata.get("/Subject") is None
    assert output_reader.metadata.get("/Creator") is None


def test_interleave_without_metadata(tmp_path):
    """Test interleaving works correctly when input has no metadata."""
    from pypdf import PdfWriter

    # Create a PDF without metadata
    input_pdf = tmp_path / "no_metadata.pdf"
    writer = PdfWriter()

    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)

    # Don't add any metadata

    with open(input_pdf, "wb") as f:
        writer.write(f)

    # Interleave the PDF
    output_pdf = tmp_path / "output.pdf"
    interleave_duplex(
        input_pdf,
        output_pdf,
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Should complete successfully without errors
    assert output_pdf.exists()
    output_reader = PdfReader(output_pdf)
    assert len(output_reader.pages) == 2
    # Metadata may be None or empty, both are acceptable
