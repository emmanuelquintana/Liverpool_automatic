import re
import zlib
from base64 import a85decode
from hashlib import sha256
from io import BytesIO

from PIL import Image
from PyPDF2 import PdfReader, PdfWriter
from PyPDF2.generic import ArrayObject, DecodedStreamObject, DictionaryObject, EncodedStreamObject, NameObject, NumberObject


# Este es el formato de las capturas generadas con drawInlineImage de ReportLab.
# ~> delimita los datos ASCII85 aunque aparezcan las letras EI dentro de ellos.
_INLINE_IMAGE = re.compile(
    rb"^BI /W (\d+) /H (\d+) /BPC 8 /CS /(RGB|G|CMYK) /F \[/A85 /Fl\] ID\r?\n"
    rb"([!-uz \t\r\n]+~>)\r?\nEI(?=\r?$)",
    re.MULTILINE,
)
_COLOR_SPACES = {b"RGB": "/DeviceRGB", b"G": "/DeviceGray", b"CMYK": "/DeviceCMYK"}


def smaller_pdf_versions(original):
    """Entrega primero una copia sin pérdida y luego copias JPEG de alta calidad."""
    smallest = len(original)
    for quality in (None, 98, 95, 92, 88):
        candidate = _rewrite_print_images(original, quality)
        if candidate is None:
            return
        if len(candidate) < smallest:
            smallest = len(candidate)
            yield candidate


def _rewrite_print_images(original, quality):
    reader = PdfReader(BytesIO(original))
    if reader.is_encrypted:
        return None
    catalog = reader.trailer["/Root"]
    if "/Perms" in catalog or any(field.get("/FT") == "/Sig" for field in (reader.get_fields() or {}).values()):
        return None

    writer = PdfWriter()
    images = {}
    for page in reader.pages:
        contents = page.get_contents()
        if contents is None:
            continue
        if isinstance(contents, ArrayObject):
            raw = b"\n".join(stream.get_object().get_data() for stream in contents)
        else:
            raw = contents.get_data()
        if not _INLINE_IMAGE.search(raw):
            continue

        resources = DictionaryObject(page["/Resources"])
        xobjects = DictionaryObject(resources.get("/XObject", DictionaryObject()).get_object())

        def replace(match):
            width, height, color_space, encoded = match.groups()
            data = a85decode(b"<~" + encoded, adobe=True)
            key = (width, height, color_space, sha256(data).digest())
            if key not in images:
                image = _image_stream(int(width), int(height), color_space, data, quality)
                images[key] = writer._add_object(image)
            reference = images[key]
            name = NameObject(f"/GoldvalImage{reference.idnum}")
            while name in xobjects and xobjects.raw_get(name) != reference:
                name = NameObject(f"{name}_")
            xobjects[name] = reference
            return name.encode("ascii") + b" Do"

        stream = DecodedStreamObject()
        stream.set_data(_INLINE_IMAGE.sub(replace, raw))
        resources[NameObject("/XObject")] = xobjects
        page[NameObject("/Resources")] = resources
        page[NameObject("/Contents")] = stream.flate_encode()

    if not images:
        return None
    writer.append_pages_from_reader(reader)
    writer._root_object.update({key: value.clone(writer) for key, value in catalog.items() if key != "/Pages"})
    if reader.metadata:
        writer.add_metadata({key: str(value) for key, value in reader.metadata.items()})
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _image_stream(width, height, color_space, data, quality):
    image_filter = "/FlateDecode"
    if quality is not None and color_space != b"CMYK" and 0 < width * height <= 64_000_000:
        mode = "RGB" if color_space == b"RGB" else "L"
        expected = width * height * len(mode)
        inflater = zlib.decompressobj()
        samples = inflater.decompress(data, expected + 1)
        if len(samples) == expected and inflater.eof:
            with Image.frombytes(mode, (width, height), samples) as picture:
                encoded = BytesIO()
                picture.save(encoded, format="JPEG", quality=quality, subsampling=0)
            if encoded.tell() < len(data):
                data = encoded.getvalue()
                image_filter = "/DCTDecode"

    stream = EncodedStreamObject()
    stream.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(width),
        NameObject("/Height"): NumberObject(height),
        NameObject("/ColorSpace"): NameObject(_COLOR_SPACES[color_space]),
        NameObject("/BitsPerComponent"): NumberObject(8),
        NameObject("/Filter"): NameObject(image_filter),
    })
    stream._data = data
    return stream
