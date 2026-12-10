"""Test the pypdf._encryption module."""
import hashlib
import os
import re
import secrets
import subprocess
import sys
from io import BytesIO
from typing import NoReturn

import pytest

import pypdf
import pypdf._crypt_providers._fallback
from pypdf import PasswordType, PdfReader, PdfWriter, Transformation
from pypdf._crypt_providers import aes_cbc_encrypt, crypt_provider
from pypdf._crypt_providers._fallback import _DEPENDENCY_ERROR_STR
from pypdf._encryption import AlgV5, CryptAES, CryptFilter, CryptRC4, EncryptAlgorithm, Encryption, _saslprep
from pypdf.errors import DependencyError, PdfReadError, PdfStreamError, WrongPasswordError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NullObject,
    NumberObject,
    TextStringObject,
)
from tests import RESOURCE_ROOT, SAMPLE_ROOT, get_data_from_url

USE_CRYPTOGRAPHY = crypt_provider[0] == "cryptography"
USE_PYCRYPTODOME = crypt_provider[0] == "pycryptodome"
HAS_AES = USE_CRYPTOGRAPHY or USE_PYCRYPTODOME


@pytest.mark.parametrize(
    ("name", "requires_aes"),
    [
        # unencrypted pdf
        ("unencrypted.pdf", False),
        # created by:
        # qpdf --encrypt "" "" 40 -- unencrypted.pdf r2-empty-password.pdf
        ("r2-empty-password.pdf", False),
        # created by:
        # qpdf --encrypt "" "" 128 -- unencrypted.pdf r3-empty-password.pdf
        ("r3-empty-password.pdf", False),
        # created by:
        # qpdf --encrypt "asdfzxcv" "" 40 -- unencrypted.pdf r2-user-password.pdf
        ("r2-user-password.pdf", False),
        # created by:
        # qpdf --encrypt "" "asdfzxcv" 40 -- unencrypted.pdf r2-owner-password.pdf
        ("r2-owner-password.pdf", False),
        # created by:
        # qpdf --encrypt "asdfzxcv" "" 128 -- unencrypted.pdf r3-user-password.pdf
        ("r3-user-password.pdf", False),
        # created by:
        # qpdf --encrypt "asdfzxcv" "" 128 --force-V4 -- unencrypted.pdf r4-user-password.pdf
        ("r4-user-password.pdf", False),
        # created by:
        # qpdf --encrypt "" "asdfzxcv" 128 --force-V4 -- unencrypted.pdf r4-owner-password.pdf
        ("r4-owner-password.pdf", False),
        # created by:
        # qpdf --encrypt "asdfzxcv" "" 128 --use-aes=y -- unencrypted.pdf r4-aes-user-password.pdf
        ("r4-aes-user-password.pdf", True),
        # created by:
        # qpdf --encrypt "" "" 256 --force-R5 -- unencrypted.pdf r5-empty-password.pdf
        ("r5-empty-password.pdf", True),
        # created by:
        # qpdf --encrypt "asdfzxcv" "" 256 --force-R5 -- unencrypted.pdf r5-user-password.pdf
        ("r5-user-password.pdf", True),
        # created by:
        # qpdf --encrypt "" "asdfzxcv" 256 --force-R5 -- unencrypted.pdf r5-owner-password.pdf
        ("r5-owner-password.pdf", True),
        # created by:
        # qpdf --encrypt "" "" 256 -- unencrypted.pdf r6-empty-password.pdf
        ("r6-empty-password.pdf", True),
        # created by:
        # qpdf --encrypt "asdfzxcv" "" 256 -- unencrypted.pdf r6-user-password.pdf
        ("r6-user-password.pdf", True),
        # created by:
        # qpdf --encrypt "" "asdfzxcv" 256 -- unencrypted.pdf r6-owner-password.pdf
        ("r6-owner-password.pdf", True),
    ],
)
def test_encryption(name, requires_aes):
    """
    Encrypted PDFs are handled correctly.

    This test function ensures that:
    - If PyCryptodome or cryptography is not available and required, a DependencyError is raised
    - Encrypted PDFs are identified correctly
    - Decryption works for encrypted PDFs
    - Metadata is properly extracted from the decrypted PDF
    """
    inputfile = RESOURCE_ROOT / "encryption" / name
    if requires_aes and not HAS_AES:
        with pytest.raises(DependencyError) as exc:
            ipdf = pypdf.PdfReader(inputfile)
            ipdf.decrypt("asdfzxcv")
            dd = dict(ipdf.metadata)
        assert exc.value.args[0] == _DEPENDENCY_ERROR_STR
        return
    ipdf = pypdf.PdfReader(inputfile)
    if str(inputfile).endswith("unencrypted.pdf"):
        assert not ipdf.is_encrypted
    else:
        assert ipdf.is_encrypted
        ipdf.decrypt("asdfzxcv")
    assert len(ipdf.pages) == 1
    dd = dict(ipdf.metadata)
    # remove empty value entry
    dd = {x[0]: x[1] for x in dd.items() if x[1]}
    assert dd == {
        "/Author": "cheng",
        "/CreationDate": "D:20220414132421+05'24'",
        "/Creator": "WPS Writer",
        "/ModDate": "D:20220414132421+05'24'",
        "/SourceModified": "D:20220414132421+05'24'",
        "/Trapped": "/False",
    }


@pytest.mark.parametrize(
    ("name", "user_passwd", "owner_passwd"),
    [
        # created by
        # qpdf --encrypt "foo" "bar" 256 -- unencrypted.pdf r6-both-passwords.pdf
        ("r6-both-passwords.pdf", "foo", "bar"),
    ],
)
@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_pdf_with_both_passwords(name, user_passwd, owner_passwd):
    """
    PDFs with both user and owner passwords are handled correctly.

    This test function ensures that:
    - Encrypted PDFs with both user and owner passwords are identified correctly
    - Decryption works for both user and owner passwords
    - The correct password type is returned after decryption
    - The number of pages is correctly identified after decryption
    """
    inputfile = RESOURCE_ROOT / "encryption" / name
    ipdf = pypdf.PdfReader(inputfile)
    assert ipdf.is_encrypted
    assert ipdf.decrypt(user_passwd) == PasswordType.USER_PASSWORD
    assert ipdf.decrypt(owner_passwd) == PasswordType.OWNER_PASSWORD
    assert len(ipdf.pages) == 1


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_aesv2_without_length_in_encrypt_dict():
    """
    AESV2-encrypted PDF without /Length in encrypt dict decrypts correctly.

    Some PDFs omit /Length in the main encrypt dict (defaulting to 40 bits),
    but AESV2 requires 128 bits. The key length should be read from the
    crypt filter dict instead.
    """
    inputfile = RESOURCE_ROOT / "encryption" / "r4-aes-v2-no-key-length.pdf"
    reader = PdfReader(inputfile)
    assert reader.is_encrypted
    result = reader.decrypt("")
    assert result in (PasswordType.USER_PASSWORD, PasswordType.OWNER_PASSWORD)
    assert len(reader.pages) == 1


@pytest.mark.parametrize(
    ("pdffile", "password"),
    [
        ("crazyones-encrypted-256.pdf", "password"),
        ("crazyones-encrypted-256.pdf", b"password"),
    ],
)
@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_read_page_from_encrypted_file_aes_256(pdffile, password):
    """
    A page can be read from an encrypted.

    This is a regression test for issue 327:
    IndexError for get_page() of decrypted file
    """
    path = RESOURCE_ROOT / pdffile
    pypdf.PdfReader(path, password=password).pages[0]


@pytest.mark.parametrize(
    "names",
    [
        (
            [
                "unencrypted.pdf",
                "r3-user-password.pdf",
                "r4-aes-user-password.pdf",
                "r5-user-password.pdf",
            ]
        ),
    ],
)
@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_merge_encrypted_pdfs(names):
    """Encrypted PDFs can be merged after decryption."""
    merger = pypdf.PdfWriter()
    files = [RESOURCE_ROOT / "encryption" / x for x in names]
    pdfs = [pypdf.PdfReader(x) for x in files]
    for pdf in pdfs:
        if pdf.is_encrypted:
            pdf.decrypt("asdfzxcv")
        merger.append(pdf)
    # no need to write to file
    merger.close()


@pytest.mark.skipif(
    USE_CRYPTOGRAPHY,
    reason="Limitations of cryptography. see https://github.com/pyca/cryptography/issues/2494",
)
@pytest.mark.parametrize(
    "cryptcls",
    [
        CryptRC4,
    ],
)
def test_encrypt_decrypt_with_cipher_class(cryptcls):
    """Encryption and decryption using a cipher class work as expected."""
    message = b"Hello World"
    key = bytes(0 for _ in range(128))  # b"secret key"
    crypt = cryptcls(key)
    assert crypt.decrypt(crypt.encrypt(message)) == message


@pytest.mark.parametrize(("idnum", "low_three_bytes"), [(2**31, 0), (2**32 + 1, 1), (0x01020304, 0x020304)])
def test_make_crypt_filter_large_object_number(idnum, low_three_bytes):
    """Object numbers above the signed 32-bit range use only their low-order three bytes."""
    reader = PdfReader(RESOURCE_ROOT / "encryption" / "r3-user-password.pdf", password="asdfzxcv")
    encryption = reader._encryption
    # Object numbers are unsigned and may exceed 2**31 in a crafted file. Only
    # the low-order three bytes feed the per-object key, so a large number must
    # not raise and must encrypt the same as the small object number formed by
    # those three bytes (given here as an independent literal).
    reference = encryption._make_crypt_filter(low_three_bytes, 0)
    crypt_filter = encryption._make_crypt_filter(idnum, 0)
    assert crypt_filter.stm_crypt.encrypt(b"hello world") == reference.stm_crypt.encrypt(b"hello world")


def test_attempt_decrypt_unencrypted_pdf():
    """Attempting to decrypt an unencrypted PDF raises a PdfReadError."""
    path = RESOURCE_ROOT / "crazyones.pdf"
    with pytest.raises(PdfReadError) as exc:
        PdfReader(path, password="nonexistent")
    assert exc.value.args[0] == "Not an encrypted file"


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_alg_v5_generate_values():
    """
    Algorithm V5 values are generated without raising exceptions.

    This test function checks if there is an exception during the value generation.
    It does not verify that the content is correct.
    """
    key = b"0123456789123451"
    values = AlgV5.generate_values(
        revision=5,
        user_password=b"foo",
        owner_password=b"bar",
        key=key,
        permissions=0,
        encrypt_metadata=True,
    )
    assert values == {
        "/U": values["/U"],
        "/UE": values["/UE"],
        "/O": values["/O"],
        "/OE": values["/OE"],
        "/Perms": values["/Perms"],
    }


@pytest.mark.parametrize(
    ("alg", "requires_aes"),
    [
        ("RC4-40", False),
        ("RC4-128", False),
        ("AES-128", True),
        ("AES-256-R5", True),
        ("AES-256", True),
        ("ABCD", False),
    ],
)
def test_pdf_encrypt(pdf_file_path, alg, requires_aes):
    user_password = secrets.token_urlsafe(10)
    owner_password = secrets.token_urlsafe(10)

    reader = PdfReader(RESOURCE_ROOT / "encryption" / "unencrypted.pdf")
    page = reader.pages[0]
    text0 = page.extract_text()

    writer = PdfWriter()
    writer.add_page(page)

    # test with invalid algorithm name
    if alg == "ABCD":
        with pytest.raises(ValueError, match=r"^Algorithm 'ABCD' NOT supported$") as exc:
            writer.encrypt(
                user_password=user_password,
                owner_password=owner_password,
                algorithm=alg,
            )
        assert exc.value.args[0] == "Algorithm 'ABCD' NOT supported"
        return

    if requires_aes and not HAS_AES:
        with pytest.raises(DependencyError) as exc:
            writer.encrypt(
                user_password=user_password,
                owner_password=owner_password,
                algorithm=alg,
            )
            with open(pdf_file_path, "wb") as output_stream:
                writer.write(output_stream)
        assert exc.value.args[0] == _DEPENDENCY_ERROR_STR
        return

    writer.encrypt(
        user_password=user_password, owner_password=owner_password, algorithm=alg
    )
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)

    reader = PdfReader(pdf_file_path)
    assert reader.is_encrypted
    assert reader.decrypt(owner_password) == PasswordType.OWNER_PASSWORD
    assert reader.decrypt(user_password) == PasswordType.USER_PASSWORD

    page = reader.pages[0]
    text1 = page.extract_text()
    assert text0 == text1


@pytest.mark.parametrize("encrypt_before_merging", [False, True])
@pytest.mark.parametrize(
    "algorithm",
    [None, pytest.param("AES-256", marks=pytest.mark.skipif(not HAS_AES, reason="No AES implementation"))],
)
def test_encrypt_keeps_merged_page_content(algorithm, encrypt_before_merging):
    """
    Encrypting a stamped page preserves the stamp and the original text.

    This is a regression test for issue #4476, based on the maintainer's reproducer.
    """
    stamp_page = PdfReader(RESOURCE_ROOT / "jpeg.pdf").pages[0]
    original = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    original_text = original.pages[0].extract_text()
    writer = PdfWriter(clone_from=original)
    if encrypt_before_merging:
        writer.encrypt("", algorithm=algorithm)
    writer.pages[0].merge_transformed_page(stamp_page, Transformation().scale(0.5))
    if not encrypt_before_merging:
        writer.encrypt("", algorithm=algorithm)
    output = BytesIO()
    writer.write(output)

    reader = PdfReader(output, password="")
    assert reader.is_encrypted
    page = reader.pages[0]
    assert b"Do" in [operator for _, operator in page.get_contents().operations]
    text = page.extract_text()
    assert original_text in text
    assert stamp_page.extract_text().strip() in text


@pytest.mark.parametrize(
    "algorithm",
    [None, pytest.param("AES-256", marks=pytest.mark.skipif(not HAS_AES, reason="No AES implementation"))],
)
def test_encrypt_preserves_stream_encoding(algorithm):
    """Encrypting an encoded stream preserves its filter and encoded bytes."""
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    content = DecodedStreamObject()
    content.set_data(b"q\n10 10 20 20 re\nf\nQ\n")
    encoded = content.flate_encode()
    page[NameObject("/Contents")] = writer._add_object(encoded)
    writer.encrypt("password", algorithm=algorithm)
    output = BytesIO()
    writer.write(output)

    reader = PdfReader(output, password="password")
    result = reader.pages[0]["/Contents"]
    assert result["/Filter"] == "/FlateDecode"
    assert result._data == encoded._data
    assert result.get_data() == content.get_data()


@pytest.mark.parametrize(
    "count",
    [1, 2, 3, 4, 5, 10],
)
def test_pdf_encrypt_multiple(pdf_file_path, count):
    user_password = secrets.token_urlsafe(10)
    owner_password = secrets.token_urlsafe(10)

    reader = PdfReader(RESOURCE_ROOT / "encryption" / "unencrypted.pdf")
    page = reader.pages[0]
    text0 = page.extract_text()

    writer = PdfWriter()
    writer.add_page(page)

    if count == 1:
        owner_password = None

    for _i in range(count):
        writer.encrypt(
            user_password=user_password,
            owner_password=owner_password,
            algorithm="RC4-128",
        )
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)

    reader = PdfReader(pdf_file_path)
    assert reader.is_encrypted
    if owner_password is None:
        # NOTICE: owner_password will set to user_password if it's None
        assert reader.decrypt(user_password) == PasswordType.OWNER_PASSWORD
    else:
        assert reader.decrypt(owner_password) == PasswordType.OWNER_PASSWORD
        assert reader.decrypt(user_password) == PasswordType.USER_PASSWORD

    page = reader.pages[0]
    text1 = page.extract_text()
    assert text0 == text1


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_aes_decrypt__empty_data_section():
    aes = CryptAES(secrets.token_bytes(16))
    for i in range(17):
        assert aes.decrypt(b"A" * i) == b""


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_aes_decrypt__wrong_padding(caplog):
    # Use fixed values for reliability in testing these.
    # Depending on the input and values chosen during encryption, some cases might
    # not raise the desired exception, but this is out of our control.
    aes = CryptAES(b"\xe8\xcd\xaeAG\xc8cMnLI\xaah\x97\x90@")
    original = b"\x9b\x9b%\x1a\ro\xf0\x17eI\xdc\x93\xbfp@\x05"
    encrypted = (
        b"L\x1f\xecj%\x00\x8dC\xb3%\xfc\x94\xf0\x14\x02\xcd\xa5\x06\x97\x86\x1e^\xfaSN"
        b"\x1b\xe1C\xce6V\x9a\x8f\xc7\xd3;Z\xe4Zi \x81\x978ms\xd5\xde"
    )

    assert aes.decrypt(encrypted) == original
    assert aes.decrypt(encrypted, strict=False) == original

    for i in range(256):
        broken = encrypted[:-1] + bytes([i])
        if broken == encrypted:
            # We will at some point in time generate the original valid encrypted bytes.
            continue
        with pytest.raises(PdfStreamError, match=r"^(Invalid padding bytes|(PKCS#7 p|P)adding is incorrect)\.$"):
            aes.decrypt(broken)

        assert aes.decrypt(broken, strict=False) != original
        assert caplog.messages != []
        assert re.match(
            (
                r"^Ignoring padding error( and keeping the data unchanged, as \d+ is not a valid padding length)?: "
                r"(Invalid padding bytes|(PKCS#7 p|P)adding is incorrect)\.$"
            ),
            caplog.messages[0]
        )
        caplog.clear()

    with pytest.raises(
            PdfStreamError,
            match=(
                r"^(The length of the provided data is not a multiple of the block length\.|"
                r"Data must be padded to 16 byte boundary in CBC mode)$"
            )
    ):
        aes.decrypt(encrypted[:-2])

    assert aes.decrypt(encrypted[:-2], strict=False) != original
    assert caplog.messages[0] == "Adding missing padding."
    assert re.match(
        (
            r"^Ignoring padding error( and keeping the data unchanged, as \d+ is not a valid padding length)?: "
            r"(Invalid padding bytes|(PKCS#7 p|P)adding is incorrect)\.$"
        ),
        caplog.messages[1]
    )


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
@pytest.mark.parametrize("last_byte", [0x00, 0x11, 0x2F, 0xFF])
def test_aes_decrypt__padding_length_out_of_range(last_byte, caplog):
    # The last byte cannot be a PKCS#7 padding length, for example with zero padding.
    key = b"\xe8\xcd\xaeAG\xc8cMnLI\xaah\x97\x90@"
    iv = b"\x00" * 16
    original = b"BT /F1 12 Tf 72 712 Td (Hello) Tj ET" + b"\x00" * 11 + bytes([last_byte])
    encrypted = iv + aes_cbc_encrypt(key, iv, original)

    with pytest.raises(PdfStreamError):
        CryptAES(key).decrypt(encrypted)

    assert CryptAES(key).decrypt(encrypted, strict=False) == original
    assert re.match(
        (
            rf"^Ignoring padding error and keeping the data unchanged, as {last_byte} is not a valid padding length: "
            r"(Invalid padding bytes|(PKCS#7 p|P)adding is incorrect)\.$"
        ),
        caplog.messages[0]
    )


@pytest.mark.samples
def test_encrypt_stream_dictionary(pdf_file_path):
    user_password = secrets.token_urlsafe(10)

    reader = PdfReader(SAMPLE_ROOT / "023-cmyk-image/cmyk-image.pdf")
    page = reader.pages[0]
    original_image_obj = reader.get_object(page.images["/I"].indirect_reference)

    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    writer.encrypt(
        user_password=user_password,
        owner_password=None,
        algorithm="RC4-128",
    )
    with open(pdf_file_path, "wb") as output_stream:
        writer.write(output_stream)

    reader = PdfReader(pdf_file_path)
    assert reader.is_encrypted
    assert reader.decrypt(user_password) == PasswordType.OWNER_PASSWORD
    page = reader.pages[0]
    decrypted_image_obj = reader.get_object(page.images["/I"].indirect_reference)

    assert decrypted_image_obj["/ColorSpace"][3] == original_image_obj["/ColorSpace"][3]


def test_are_permissions_valid_none_for_unencrypted():
    """are_permissions_valid is None for unencrypted documents."""
    reader = PdfReader(RESOURCE_ROOT / "encryption" / "unencrypted.pdf")
    assert reader.are_permissions_valid is None


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_are_permissions_valid_none_before_decrypt():
    """are_permissions_valid is None for encrypted documents before decrypt()."""
    reader = PdfReader(RESOURCE_ROOT / "encryption" / "r6-both-passwords.pdf")
    assert reader.are_permissions_valid is None


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_are_permissions_valid_true_for_valid_r6():
    """are_permissions_valid is True when /Perms integrity check passes."""
    reader = PdfReader(RESOURCE_ROOT / "encryption" / "r6-owner-password.pdf")
    reader.decrypt("usersecret")
    assert reader.are_permissions_valid is True


def test_are_permissions_valid_true_for_v4():
    """are_permissions_valid defaults to True for V4 encryption (no /Perms field)."""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "encryption" / "unencrypted.pdf")
    writer.encrypt(user_password="user", owner_password="owner", algorithm="RC4-128")
    output = BytesIO()
    writer.write(output)
    reader = PdfReader(output)
    reader.decrypt("user")
    assert reader.are_permissions_valid is True


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_are_permissions_valid_false_when_tampered():
    """are_permissions_valid is False when /Perms has been tampered with."""
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "encryption" / "unencrypted.pdf")
    writer.encrypt(user_password="user", owner_password="owner", algorithm="AES-256")
    output = BytesIO()
    writer.write(output)

    # Tamper with /Perms by modifying the raw bytes
    data = bytearray(output.getvalue())
    perms_marker = b"/Perms "
    idx = data.find(perms_marker)
    assert idx != -1, "/Perms not found in PDF"
    # Find the hex string value after /Perms and corrupt a byte
    start = data.index(b"<", idx)
    data[start + 2] ^= 0xFF  # flip bits in the first byte of the hex string
    tampered = BytesIO(bytes(data))

    reader = PdfReader(tampered)
    reader.decrypt("user")
    assert reader.are_permissions_valid is False


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_aes256_decrypt_does_not_call_md5(monkeypatch):
    """AES-256 decryption must not call hashlib.md5().

    On FIPS-enabled systems hashlib.md5() raises an error, so reading an AES-256
    PDF must succeed even when MD5 is blocked.
    """
    def _fips_md5(*args: object, **kwargs: object) -> NoReturn:
        raise ValueError("[digital envelope routines] unsupported: md5 blocked by FIPS")

    monkeypatch.setattr(hashlib, "md5", _fips_md5)

    reader = PdfReader(RESOURCE_ROOT / "encryption" / "r6-empty-password.pdf")
    result = reader.decrypt("")
    assert result != PasswordType.NOT_DECRYPTED
    assert len(reader.pages) > 0
    reader.pages[0].extract_text()


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_reader__decryption_error_handling(caplog) -> None:
    """A string with broken padding aborts a strict read and is only logged otherwise."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.root_object[NameObject("/Lang")] = TextStringObject("en-GB")
    writer.encrypt(user_password="", algorithm="AES-128")
    output = BytesIO()
    writer.write(output)

    # The encrypted /Lang value is a CBC initialisation vector followed by a single block.
    # XOR-ing the padding length into the last byte of the initialisation vector turns the
    # final plaintext byte into 0x00, which is not a valid PKCS#7 padding length.
    data = output.getvalue()
    encrypted = re.search(rb"/Lang <([0-9a-f]{64})>", data)[1]
    tampered = bytearray(bytes.fromhex(encrypted.decode()))
    tampered[15] ^= 16 - len(b"en-GB")
    data = data.replace(encrypted, tampered.hex().encode())

    reader = PdfReader(BytesIO(data), strict=False)
    assert len(reader.pages) == 1
    assert caplog.messages != []
    assert re.match(
        (
            r"^Ignoring padding error and keeping the data unchanged, as 46 is not a valid padding length: "
            r"(Invalid padding bytes|(PKCS#7 p|P)adding is incorrect)\.$"
        ),
        caplog.messages[0]
    )

    with pytest.raises(PdfStreamError, match=r"^(Invalid padding bytes|(PKCS#7 p|P)adding is incorrect)\.$"):
        reader = PdfReader(BytesIO(data), strict=True)
        _ = list(reader.pages)


@pytest.mark.enable_socket
@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_reader__signature_contents_of_encrypted_document(caplog) -> None:
    """The signature value is stored unencrypted and read as-is (ISO 32000-2, section 7.6.2)."""
    url = "https://github.com/user-attachments/files/26631168/757.pdf"
    name = "issue3725.pdf"
    data = get_data_from_url(url=url, name=name)
    # The signature value is the only long hexadecimal /Contents string in this file. Taking it
    # from the raw bytes gives the expected value without going through pypdf's own decryption,
    # both for the file itself and for the output written below.
    contents_pattern = re.compile(rb"/Contents\s*<([0-9A-Fa-f]{64,})>")
    expected = bytes.fromhex(contents_pattern.search(data)[1].decode())
    assert expected.startswith(b"\x30\x82")  # DER-encoded CMS signature

    reader = PdfReader(BytesIO(data), strict=True)
    assert len(reader.pages) == 7
    signature = reader.root_object["/Perms"]["/UR3"]
    assert signature["/Type"] == "/Sig"
    assert signature["/Contents"] == expected
    assert caplog.messages == []

    # Cloning uses a non-strict reader, as the /Metadata stream of this file is unencrypted,
    # which looks like a separate matter.
    writer = PdfWriter(clone_from=PdfReader(BytesIO(data)))
    writer.encrypt(user_password="", algorithm="AES-128")
    output = BytesIO()
    writer.write(output)
    assert bytes.fromhex(contents_pattern.search(output.getvalue())[1].decode()) == expected


@pytest.mark.parametrize(("password", "expected"), [
    ("password", "password"),          # plain ASCII unchanged
    ("USER", "USER"),                  # case preserved (RFC 4013 example 3)
    ("I\u00adX", "IX"),                # B.1 soft hyphen mapped to nothing (RFC 4013 example 1)
    ("a\u00a0b", "a b"),               # C.1.2 non-ASCII space mapped to U+0020
    ("\u00aa", "a"),                   # NFKC normalization (RFC 4013 example 4)
    ("\u2168", "IX"),                  # NFKC normalization (RFC 4013 example 5)
    ("pässwört", "pässwört"),          # normal unicode passthrough after NFKC
    ("", ""),                          # empty string passes through
    ("\u0627\u0628", "\u0627\u0628"),  # pure RandALCat at both edges passes
])
def test_saslprep_valid(password: str, expected: str) -> None:
    assert _saslprep(password) == expected


@pytest.mark.parametrize(("password", "match"), [
    ("\u0007", "ASCII control character"),                            # RFC 4013 example 6
    ("\u06dd", "non-ASCII control character"),                        # U+06DD ARABIC END OF AYAH
    ("\ue000", "private use character"),
    ("\ufdd0", "non-character code point"),
    ("\ufffd", "inappropriate for plain text"),                       # U+FFFD REPLACEMENT CHARACTER
    ("\u2ff0", "inappropriate for canonical representation"),
    ("\u200e", "change display properties"),
    ("\U000e0001", "tagging character"),
    ("\u0627a\u0628", r"RandALCat.*must not.*LCat"),                  # RFC 4013 example 7
    ("\u0627\u0628\u0030", "must start and end"),                     # RandALCat not at edges
])
def test_saslprep_invalid(password: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        _saslprep(password)


@pytest.mark.parametrize(("alg", "password", "expected"), [
    (EncryptAlgorithm.AES_256, b"raw bytes", b"raw bytes"),           # bytes passthrough, V5
    (EncryptAlgorithm.AES_128, b"raw bytes", b"raw bytes"),           # bytes passthrough, V4
    (EncryptAlgorithm.AES_256, "pässwört", "pässwört".encode()),      # normal unicode SASLprepped + UTF-8, V5
    (EncryptAlgorithm.AES_128, "pässwört", "pässwört".encode("latin-1")),  # V4 uses latin-1
    (EncryptAlgorithm.AES_128, "\u4e2d", "\u4e2d".encode()),          # V4 non-latin-1 falls back to UTF-8
])
def test_encode_password_valid(alg: EncryptAlgorithm, password, expected: bytes) -> None:
    enc = Encryption.make(alg, -1, b"\x00" * 16)
    assert enc._encode_password(password, strict=True) == expected


def test_encode_password_strict_raises_on_prohibited() -> None:
    """strict=True raises ValueError on SASLprep-prohibited characters."""
    enc = Encryption.make(EncryptAlgorithm.AES_256, -1, b"\x00" * 16)
    with pytest.raises(ValueError, match="SASLprep normalization failed"):
        enc._encode_password("pass\x07word", strict=True)


def test_encode_password_nonstrict_warns_and_falls_back(caplog) -> None:
    """strict=False logs a warning and returns plain UTF-8."""
    enc = Encryption.make(EncryptAlgorithm.AES_256, -1, b"\x00" * 16)
    result = enc._encode_password("pass\x07word", strict=False)
    assert result == b"pass\x07word"
    assert any("SASLprep normalization failed" in m for m in caplog.messages)


def _assert_rc4_fallback(operations: str) -> None:
    """Run ``operations`` in a subprocess where cryptography's ARC4 is unavailable.

    ``CRYPTOGRAPHY_OPENSSL_NO_LEGACY=1`` makes ARC4 raise ``UnsupportedAlgorithm``.
    Each snippet first runs the operation under test (taking the ``UnsupportedAlgorithm`` branch that activates the
    pure-Python fallback) and then the reverse operation (taking the already-activated fallback path).
    """
    code = (
        "from pypdf._crypt_providers import rc4_encrypt, rc4_decrypt, CryptRC4; "
        "key = b'mykey'; pt = b'Encrypted text'; ct = bytes.fromhex('1308e61c0d34c903eef093fd2478'); "
        + operations
    )
    env = {**os.environ, "CRYPTOGRAPHY_OPENSSL_NO_LEGACY": "1"}
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)  # noqa: S603
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not USE_CRYPTOGRAPHY, reason="Exercises the cryptography provider's RC4 fallback")
def test_rc4_fallback_when_cryptography_drops_rc4_rc4_encrypt() -> None:
    """The module-level rc4_encrypt helper falls back to pure-Python RC4 when ARC4 is rejected."""
    _assert_rc4_fallback("assert rc4_encrypt(key, pt) == ct; assert rc4_decrypt(key, ct) == pt")


@pytest.mark.skipif(not USE_CRYPTOGRAPHY, reason="Exercises the cryptography provider's RC4 fallback")
def test_rc4_fallback_when_cryptography_drops_rc4_rc4_decrypt() -> None:
    """The module-level rc4_decrypt helper falls back to pure-Python RC4 when ARC4 is rejected."""
    _assert_rc4_fallback("assert rc4_decrypt(key, ct) == pt; assert rc4_encrypt(key, pt) == ct")


@pytest.mark.skipif(not USE_CRYPTOGRAPHY, reason="Exercises the cryptography provider's RC4 fallback")
def test_rc4_fallback_when_cryptography_drops_rc4_cryptrc4_encrypt() -> None:
    """CryptRC4.encrypt falls back to pure-Python RC4 when ARC4 is rejected."""
    _assert_rc4_fallback("assert CryptRC4(key).encrypt(pt) == ct; assert CryptRC4(key).decrypt(ct) == pt")


@pytest.mark.skipif(not USE_CRYPTOGRAPHY, reason="Exercises the cryptography provider's RC4 fallback")
def test_rc4_fallback_when_cryptography_drops_rc4_cryptrc4_decrypt() -> None:
    """CryptRC4.decrypt falls back to pure-Python RC4 when ARC4 is rejected."""
    _assert_rc4_fallback("assert CryptRC4(key).decrypt(ct) == pt; assert CryptRC4(key).encrypt(pt) == ct")


@pytest.mark.skipif(not USE_CRYPTOGRAPHY, reason="Exercises the cryptography provider's RC4 fallback")
def test_rc4_fallback_warns_once(caplog, monkeypatch) -> None:
    """Ciphers constructed before the fallback latches warn only once between them."""
    from cryptography.exceptions import UnsupportedAlgorithm  # noqa: PLC0415

    class _RejectingCipher:
        def encryptor(self) -> NoReturn:
            raise UnsupportedAlgorithm("cipher RC4 in None mode is not supported")

        def decryptor(self) -> NoReturn:
            raise UnsupportedAlgorithm("cipher RC4 in None mode is not supported")

    monkeypatch.setattr(CryptRC4, "_is_rc4_supported", True)  # restored on teardown
    first, second = CryptRC4(b"mykey"), CryptRC4(b"mykey")
    first.cipher = second.cipher = _RejectingCipher()

    plaintext, ciphertext = b"Encrypted text", bytes.fromhex("1308e61c0d34c903eef093fd2478")
    assert first.encrypt(plaintext) == ciphertext
    assert second.decrypt(ciphertext) == plaintext  # already latched: no second warning
    assert CryptRC4._is_rc4_supported is False
    assert sum("RC4 is not supported" in message for message in caplog.messages) == 1


@pytest.mark.skipif(not USE_CRYPTOGRAPHY, reason="Requires the cryptography provider")
def test_read_rc4_pdf_with_48_bit_key(caplog, monkeypatch) -> None:
    from pypdf._crypt_providers import _cryptography  # noqa: PLC0415

    monkeypatch.setattr(CryptRC4, "_is_rc4_supported", True)
    monkeypatch.setattr(_cryptography, "_warned_rc4_key_sizes", set())
    path = RESOURCE_ROOT / "encryption" / "rc4-len48.pdf"

    reader = PdfReader(path, password="pw")
    metadata = reader.metadata

    assert metadata is not None
    assert metadata.title == "hello"
    assert CryptRC4._is_rc4_supported is True
    assert caplog.messages.count(
        "cryptography does not support 48-bit RC4 keys; "
        "falling back to the pure-Python RC4 implementation."
    ) == 1


@pytest.mark.parametrize(
    ("algorithm", "requires_aes"),
    [
        ("RC4-128", False),
        ("AES-128", True),
        ("AES-256", True),
    ],
)
def test_xmp_metadata_of_encrypted_document(algorithm, requires_aes):
    """The document metadata stream is decrypted when /EncryptMetadata is true."""
    if requires_aes and not HAS_AES:
        pytest.skip("No AES implementation")
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "commented-xmp.pdf")
    writer.encrypt(user_password="user", owner_password="owner", algorithm=algorithm)
    output = BytesIO()
    writer.write(output)

    reader = PdfReader(output, password="user")
    assert reader.xmp_metadata.stream.get_data().startswith(b"<?xpacket")


@pytest.mark.skipif(not HAS_AES, reason="No AES implementation")
def test_xmp_metadata_with_cleartext_metadata():
    """The document metadata stream is read as-is when /EncryptMetadata is false."""
    # created by:
    # qpdf --encrypt "foo" "bar" 256 --cleartext-metadata -- commented-xmp.pdf r6-cleartext-metadata.pdf
    path = RESOURCE_ROOT / "encryption" / "r6-cleartext-metadata.pdf"
    reader = PdfReader(path, password="foo")
    assert reader.xmp_metadata.stream.get_data().startswith(b"<?xpacket")

    # Cleartext metadata is readable without knowing the password.
    reader = PdfReader(path)
    assert reader.xmp_metadata.stream.get_data().startswith(b"<?xpacket")


@pytest.mark.parametrize("signature_type", ["/Sig", "/DocTimeStamp", None])
def test_crypt_filter_keeps_signature_contents(signature_type):
    """The /Contents of a signature dictionary is neither encrypted nor decrypted (ISO 32000-2, section 7.6.2)."""
    crypt = CryptRC4(b"secret key")
    crypt_filter = CryptFilter(crypt, crypt, crypt)
    signature_value = b"\x30\x82signature value"
    signature = DictionaryObject(
        {
            NameObject("/Contents"): ByteStringObject(signature_value),
            NameObject("/Name"): TextStringObject("Signer"),
        }
    )
    if signature_type is None:
        # /Type is optional, in which case /ByteRange identifies the dictionary.
        signature[NameObject("/ByteRange")] = ArrayObject(
            [NumberObject(0), NumberObject(1), NumberObject(2), NumberObject(3)]
        )
    else:
        signature[NameObject("/Type")] = NameObject(signature_type)
    field = DictionaryObject(
        {
            NameObject("/V"): signature,
            # The /Contents of other dictionaries, like the text of an annotation, stay encrypted.
            NameObject("/Kids"): ArrayObject(
                [
                    DictionaryObject(
                        {
                            NameObject("/Type"): NameObject("/Annot"),
                            NameObject("/Contents"): TextStringObject("Annotation text"),
                        }
                    )
                ]
            ),
        }
    )

    encrypted = crypt_filter.encrypt_object(field)
    assert encrypted["/V"]["/Contents"] == signature_value
    assert encrypted["/V"]["/Name"] == crypt.encrypt(b"Signer")
    assert encrypted["/Kids"][0]["/Contents"] == crypt.encrypt(b"Annotation text")

    decrypted = crypt_filter.decrypt_object(encrypted)
    assert decrypted["/V"]["/Contents"] == signature_value
    assert decrypted["/V"]["/Name"] == "Signer"
    assert decrypted["/Kids"][0]["/Contents"] == "Annotation text"


def _read_mutated_pdf(name: str, replacements: list[tuple[bytes, bytes]]) -> BytesIO:
    data = (RESOURCE_ROOT / "encryption" / name).read_bytes()
    for old, new in replacements:
        assert old in data
        assert len(old) == len(new)
        data = data.replace(old, new)
    return BytesIO(data)


@pytest.mark.parametrize(
    ("name", "replacements", "message"),
    [
        (
            "r2-user-password.pdf",
            [(b"/O <", b"/Q <")],
            "/O entry of the encryption dictionary is missing",
        ),
        (
            "r2-user-password.pdf",
            [(b"/U <", b"/Q <")],
            "/U entry of the encryption dictionary is missing",
        ),
        (
            "r2-user-password.pdf",
            [(b"/R 2", b"/Z 2")],
            "/R entry of the encryption dictionary is missing",
        ),
        (
            "r2-user-password.pdf",
            [(b"/P -4", b"/Q -4")],
            "/P entry of the encryption dictionary is missing",
        ),
        (
            "r2-user-password.pdf",
            [(b"/R 2", b"/R /")],
            "/R entry of the encryption dictionary is not a number",
        ),
        (
            "r2-user-password.pdf",
            [(
                b"<6e49439a53d94cc0dcc7261742621c471290a24e838d3ba4d07db663d1383944>",
                b"1111111111" + b" " * 56,
            )],
            "/O entry of the encryption dictionary is not a string",
        ),
        (
            "r4-user-password.pdf",
            [(b"/Length 128", b"/Length /x8")],
            "/Length entry of the encryption dictionary is not a number",
        ),
        (
            "r4-user-password.pdf",
            [(b"/CF <<", b"/CX <<")],
            "Crypt filter /StdCF is missing from /CF or not a dictionary",
        ),
        (
            "r4-user-password.pdf",
            [(b"<< /StdCF <<", b"<< /SxdCF <<")],
            "Crypt filter /StdCF is missing from /CF or not a dictionary",
        ),
        (
            "r4-user-password.pdf",
            [(
                b"/CF << /StdCF << /AuthEvent /DocOpen /CFM /V2 /Length 16 >> >>",
                b"/CF 1" + b" " * 57,
            )],
            "/CF entry of the encryption dictionary is not a dictionary",
        ),
        (
            "r4-user-password.pdf",
            [(b"/StmF /StdCF", b"/StmF [0 42]")],
            "/StmF entry of the encryption dictionary is not a name",
        ),
        (
            "r2-user-password.pdf",
            [(b"/Encrypt 15 0 R", b"/Encrypt 99 0 R")],
            "/Encrypt entry of the trailer is not a dictionary",
        ),
    ],
)
def test_malformed_encryption_dictionary(name, replacements, message):
    """A malformed /Encrypt dictionary raises PdfReadError naming the broken entry."""
    stream = _read_mutated_pdf(name, replacements)
    with pytest.raises(PdfReadError, match=f"^{re.escape(message)}$"):
        PdfReader(stream, password="asdfzxcv")


def test_crypt_filter_without_cfm_is_unsupported():
    """A crypt filter without /CFM defaults to the unsupported /None method."""
    stream = _read_mutated_pdf("r4-user-password.pdf", [(b"/CFM /V2", b"/CXM /V2")])
    message = "StmF Method /None NOT supported!"
    with pytest.raises(NotImplementedError, match=f"^{re.escape(message)}$"):
        PdfReader(stream, password="asdfzxcv")


def test_v4_encryption_without_crypt_filters():
    """/CF is only needed when /StmF or /StrF name a crypt filter; both default to /Identity."""
    stream = _read_mutated_pdf(
        "r4-user-password.pdf",
        [(b"/CF <<", b"/CX <<"), (b"/StmF /StdCF", b"/SxmF /StdCF"), (b"/StrF /StdCF", b"/SxrF /StdCF")],
    )
    reader = PdfReader(stream, password="asdfzxcv")
    assert len(reader.pages) == 1


@pytest.mark.parametrize(
    ("replacements", "message"),
    [
        (
            [(
                b"[<fce2fe96b7e142b4a0576f61e2e9c441><2f9c80ae273b77a6104492a487b87336>]",
                b"[]" + b" " * 68,
            )],
            "Ignoring malformed /ID entry of the trailer",
        ),
        (
            [(
                b"[<fce2fe96b7e142b4a0576f61e2e9c441><2f9c80ae273b77a6104492a487b87336>]",
                b"123" + b" " * 67,
            )],
            "Ignoring malformed /ID entry of the trailer",
        ),
        (
            [(b"<fce2fe96b7e142b4a0576f61e2e9c441>", b" " + b"1" * 32 + b" ")],
            "Ignoring non-string first /ID entry of the trailer",
        ),
    ],
)
def test_malformed_id_entry_is_ignored(caplog, replacements, message):
    """A malformed trailer /ID warns and falls back to the empty file ID, so the password key does not match."""
    stream = _read_mutated_pdf("r2-user-password.pdf", replacements)
    with pytest.raises(WrongPasswordError):
        PdfReader(stream, password="asdfzxcv")
    assert message in caplog.messages


def _build_minimal_encryption_dictionary() -> DictionaryObject:
    entry = DictionaryObject()
    entry[NameObject("/Filter")] = NameObject("/Standard")
    entry[NameObject("/V")] = NumberObject(1)
    entry[NameObject("/R")] = NumberObject(2)
    entry[NameObject("/P")] = NumberObject(-4)
    entry[NameObject("/O")] = ByteStringObject(b"0" * 32)
    entry[NameObject("/U")] = ByteStringObject(b"0" * 32)
    return entry


def test_read_non_boolean_encrypt_metadata(caplog):
    """A non-boolean /EncryptMetadata falls back to the default, a null one is treated as absent."""
    entry = _build_minimal_encryption_dictionary()
    entry[NameObject("/EncryptMetadata")] = NameObject("/Yes")
    assert Encryption.read(entry, b"").encrypt_metadata is True
    assert "Ignoring non-boolean /EncryptMetadata entry of the encryption dictionary" in caplog.messages

    caplog.clear()
    entry[NameObject("/EncryptMetadata")] = NullObject()
    assert Encryption.read(entry, b"").encrypt_metadata is True
    assert caplog.messages == []


def test_read_non_string_oe_entry():
    entry = _build_minimal_encryption_dictionary()
    entry[NameObject("/OE")] = NumberObject(42)
    with pytest.raises(PdfReadError, match=r"^/OE entry of the encryption dictionary is not a string$"):
        Encryption.read(entry, b"")


@pytest.mark.parametrize(
    ("function_name", "args"),
    [
        ("aes_ecb_encrypt", (b"k" * 16, b"d" * 16)),
        ("aes_ecb_decrypt", (b"k" * 16, b"d" * 16)),
        ("aes_cbc_encrypt", (b"k" * 16, b"i" * 16, b"d" * 16)),
        ("aes_cbc_decrypt", (b"k" * 16, b"i" * 16, b"d" * 16)),
    ],
)
def test_fallback_provider__aes_requires_dependency(function_name, args):
    """Without a crypto library, every AES helper of the fallback provider refuses to work."""
    function = getattr(pypdf._crypt_providers._fallback, function_name)
    with pytest.raises(DependencyError, match=rf"^{re.escape(_DEPENDENCY_ERROR_STR)}$"):
        function(*args)


@pytest.mark.parametrize(
    ("key", "plaintext", "ciphertext"),
    [
        (b"Key", b"Plaintext", "bbf316e8d940af0ad3"),
        (b"Wiki", b"pedia", "1021bf0420"),
        (b"Secret", b"Attack at dawn", "45a01f645fc35b383552544b9bf5"),
        (b"mykey", b"", ""),
    ],
)
def test_fallback_provider__rc4_known_values(key, plaintext, ciphertext):
    """The pure-Python RC4 gives the published test vectors."""
    crypt = pypdf._crypt_providers._fallback.CryptRC4(key)
    assert crypt.encrypt(plaintext).hex() == ciphertext
    assert crypt.decrypt(bytes.fromhex(ciphertext)) == plaintext


def test_fallback_provider__rc4_keeps_leading_zero_bytes():
    """Data that encrypts to leading zero bytes keeps its length."""
    key = b"mykey"
    keystream = pypdf._crypt_providers._fallback.rc4_encrypt(key, bytes(1000))
    assert pypdf._crypt_providers._fallback.rc4_encrypt(key, keystream) == bytes(1000)
    assert pypdf._crypt_providers._fallback.rc4_decrypt(key, bytes(1000)) == keystream


def test_encrypt__empty_owner_password_uses_user_password():
    """An empty owner password is replaced by the user password (Algorithm 3, step a)."""
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    writer.encrypt(user_password="userpwd", owner_password="", algorithm="RC4-128")
    output = BytesIO()
    writer.write(output)

    reader = PdfReader(output)
    assert reader.decrypt("userpwd") == PasswordType.OWNER_PASSWORD
    assert len(reader.pages) == 1
