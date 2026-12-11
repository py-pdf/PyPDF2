# Copyright (c) 2022, exiledkingcc
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met:
#
# * Redistributions of source code must retain the above copyright notice,
# this list of conditions and the following disclaimer.
# * Redistributions in binary form must reproduce the above copyright notice,
# this list of conditions and the following disclaimer in the documentation
# and/or other materials provided with the distribution.
# * The name of the author may not be used to endorse or promote products
# derived from this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.
import hashlib
import secrets
import stringprep
import struct
import unicodedata
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any

from pypdf._crypt_providers import (
    CryptAES,
    CryptBase,
    CryptIdentity,
    CryptRC4,
    aes_cbc_decrypt,
    aes_cbc_encrypt,
    aes_ecb_decrypt,
    aes_ecb_encrypt,
    rc4_decrypt,
    rc4_encrypt,
)

from ._utils import logger_warning
from .errors import PdfReadError
from .generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    ContentStream,
    DictionaryObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
    create_string_object,
)


class CryptFilter:
    def __init__(
        self,
        stm_crypt: CryptBase,
        str_crypt: CryptBase,
        ef_crypt: CryptBase,
    ) -> None:
        self.stm_crypt = stm_crypt
        self.str_crypt = str_crypt
        self.ef_crypt = ef_crypt

    def encrypt_object(self, obj: PdfObject) -> PdfObject:
        if isinstance(obj, ByteStringObject):
            data = self.str_crypt.encrypt(obj.original_bytes)
            obj = ByteStringObject(data)
        elif isinstance(obj, TextStringObject):
            data = self.str_crypt.encrypt(obj.get_encoded_bytes())
            obj = ByteStringObject(data)
        elif isinstance(obj, StreamObject):
            obj2 = StreamObject()
            obj2.update(obj)
            # ContentStream builds its bytes lazily from operations. Other streams
            # must retain their encoded bytes and filters during encryption.
            data = obj.get_data() if isinstance(obj, ContentStream) else obj._data
            obj2.set_data(self.stm_crypt.encrypt(data))
            for key, value in obj.items():  # Don't forget the Stream dict.
                obj2[key] = self.encrypt_object(value)
            obj = obj2
        elif isinstance(obj, DictionaryObject):
            obj2 = DictionaryObject()  # type: ignore[assignment]
            for key, value in obj.items():
                obj2[key] = self.encrypt_object(value)
            obj = obj2
        elif isinstance(obj, ArrayObject):
            obj = ArrayObject(self.encrypt_object(x) for x in obj)
        return obj

    def decrypt_object(self, obj: PdfObject, *, strict: bool = True) -> PdfObject:
        if isinstance(obj, (ByteStringObject, TextStringObject)):
            data = self.str_crypt.decrypt(obj.original_bytes, strict=strict)
            obj = create_string_object(data)
        elif isinstance(obj, StreamObject):
            obj._data = self.stm_crypt.decrypt(obj._data, strict=strict)
            for key, value in obj.items():  # Don't forget the Stream dict.
                obj[key] = self.decrypt_object(value, strict=strict)
        elif isinstance(obj, DictionaryObject):
            for key, value in obj.items():
                obj[key] = self.decrypt_object(value, strict=strict)
        elif isinstance(obj, ArrayObject):
            for i in range(len(obj)):
                obj[i] = self.decrypt_object(obj[i], strict=strict)
        return obj


_PADDING = (
    b"\x28\xbf\x4e\x5e\x4e\x75\x8a\x41\x64\x00\x4e\x56\xff\xfa\x01\x08"
    b"\x2e\x2e\x00\xb6\xd0\x68\x3e\x80\x2f\x0c\xa9\xfe\x64\x53\x69\x7a"
)


def _padding(data: bytes) -> bytes:
    return (data + _PADDING)[:32]


# Module-level constant for SASLprep prohibited character checks (RFC 4013 §2.3)
_SASLPREP_PROHIBITED_CHECKS = (
    (stringprep.in_table_c12, "non-ASCII space character"),
    (stringprep.in_table_c21, "ASCII control character"),
    (stringprep.in_table_c22, "non-ASCII control character"),
    (stringprep.in_table_c3, "private use character"),
    (stringprep.in_table_c4, "non-character code point"),
    (stringprep.in_table_c5, "surrogate code point"),
    (stringprep.in_table_c6, "inappropriate for plain text"),
    (stringprep.in_table_c7, "inappropriate for canonical representation"),
    (stringprep.in_table_c8, "change display properties/deprecated"),
    (stringprep.in_table_c9, "tagging character"),
    (stringprep.in_table_a1, "unassigned code point"),
)


class AlgV4:
    @staticmethod
    def compute_key(
        password: bytes,
        revision: int,
        key_size: int,
        owner_password_entry: bytes,
        permissions: int,
        id1_entry: bytes,
        encrypt_metadata: bool,
    ) -> bytes:
        """
        Algorithm 2: Computing an encryption key.

        a) Pad or truncate the password string to exactly 32 bytes. If the
           password string is more than 32 bytes long,
           use only its first 32 bytes; if it is less than 32 bytes long, pad it
           by appending the required number of
           additional bytes from the beginning of the following padding string:
                < 28 BF 4E 5E 4E 75 8A 41 64 00 4E 56 FF FA 01 08
                2E 2E 00 B6 D0 68 3E 80 2F 0C A9 FE 64 53 69 7A >
           That is, if the password string is n bytes long, append
           the first 32 - n bytes of the padding string to the end
           of the password string. If the password string is empty
           (zero-length), meaning there is no user password,
           substitute the entire padding string in its place.
        b) Initialize the MD5 hash function and pass the result of step (a)
           as input to this function.
        c) Pass the value of the encryption dictionary’s O entry to the
           MD5 hash function. ("Algorithm 3: Computing
           the encryption dictionary’s O (owner password) value" shows how the
           O value is computed.)
        d) Convert the integer value of the P entry to a 32-bit unsigned binary
           number and pass these bytes to the
           MD5 hash function, low-order byte first.
        e) Pass the first element of the file’s file identifier array (the value
           of the ID entry in the document’s trailer
           dictionary; see Table 15) to the MD5 hash function.
        f) (Security handlers of revision 4 or greater) If document metadata is
           not being encrypted, pass 4 bytes with
           the value 0xFFFFFFFF to the MD5 hash function.
        g) Finish the hash.
        h) (Security handlers of revision 3 or greater) Do the following
           50 times: Take the output from the previous
           MD5 hash and pass the first n bytes of the output as input into a new
           MD5 hash, where n is the number of
           bytes of the encryption key as defined by the value of the encryption
           dictionary’s Length entry.
        i) Set the encryption key to the first n bytes of the output from the
           final MD5 hash, where n shall always be 5
           for security handlers of revision 2 but, for security handlers of
           revision 3 or greater, shall depend on the
           value of the encryption dictionary’s Length entry.

        Args:
            password: The encryption secret as a bytes-string
            revision: The encryption revision (see PDF standard)
            key_size: The size of the key in bits
            owner_password_entry: The owner entry
            permissions: A set of flags specifying which operations shall be permitted
                when the document is opened with user access. If bit 2 is set to 1,
                all other bits are ignored and all operations are permitted.
                If bit 2 is set to 0, permission for operations are based on the
                values of the remaining flags defined in Table 24.
            id1_entry:
            encrypt_metadata: A boolean indicating if the metadata is encrypted.

        Returns:
            The u_hash digest of length key_size

        """
        a = _padding(password)
        u_hash = hashlib.md5(a)
        u_hash.update(owner_password_entry)
        u_hash.update(struct.pack("<I", permissions))
        u_hash.update(id1_entry)
        if revision >= 4 and not encrypt_metadata:
            u_hash.update(b"\xff\xff\xff\xff")
        u_hash_digest = u_hash.digest()
        length = key_size // 8
        if revision >= 3:
            for _ in range(50):
                u_hash_digest = hashlib.md5(u_hash_digest[:length]).digest()
        return u_hash_digest[:length]

    @staticmethod
    def compute_owner_password_value_key(owner_password: bytes, revision: int, key_size: int) -> bytes:
        """
        Algorithm 3: Computing the encryption dictionary’s O (owner password) value.

        a) Pad or truncate the owner password string as described in step (a)
           of "Algorithm 2: Computing an encryption key".
           If there is no owner password, use the user password instead.
        b) Initialize the MD5 hash function and pass the result of step (a) as
           input to this function.
        c) (Security handlers of revision 3 or greater) Do the following 50 times:
           Take the output from the previous
           MD5 hash and pass it as input into a new MD5 hash.
        d) Create an RC4 encryption key using the first n bytes of the output
           from the final MD5 hash, where n shall
           always be 5 for security handlers of revision 2 but, for security
           handlers of revision 3 or greater, shall
           depend on the value of the encryption dictionary’s Length entry.
        e) Pad or truncate the user password string as described in step (a) of
           "Algorithm 2: Computing an encryption key".
        f) Encrypt the result of step (e), using an RC4 encryption function with
           the encryption key obtained in step (d).
        g) (Security handlers of revision 3 or greater) Do the following 19 times:
           Take the output from the previous
           invocation of the RC4 function and pass it as input to a new
           invocation of the function; use an encryption
           key generated by taking each byte of the encryption key obtained in
           step (d) and performing an XOR
           (exclusive or) operation between that byte and the single-byte value
           of the iteration counter (from 1 to 19).
        h) Store the output from the final invocation of the RC4 function as
           the value of the O entry in the encryption dictionary.

        Args:
            owner_password:
            revision: The encryption revision (see PDF standard)
            key_size: The size of the key in bits

        Returns:
            The RC4 key

        """
        a = _padding(owner_password)
        o_hash_digest = hashlib.md5(a).digest()

        if revision >= 3:
            for _ in range(50):
                o_hash_digest = hashlib.md5(o_hash_digest).digest()

        return o_hash_digest[: key_size // 8]

    @staticmethod
    def compute_owner_password_value(rc4_key: bytes, user_password: bytes, revision: int) -> bytes:
        """
        See :func:`compute_owner_password_value_key`.

        Args:
            rc4_key:
            user_password:
            revision: The encryption revision (see PDF standard)

        Returns:
            The RC4 encrypted

        """
        a = _padding(user_password)
        rc4_enc = rc4_encrypt(rc4_key, a)
        if revision >= 3:
            for i in range(1, 20):
                key = bytes(x ^ i for x in rc4_key)
                rc4_enc = rc4_encrypt(key, rc4_enc)
        return rc4_enc

    @staticmethod
    def compute_user_password_value(key: bytes, revision: int, id1_entry: bytes) -> bytes:
        """
        Algorithm 4: Computing the encryption dictionary’s U (user password) value.

        (Security handlers of revision 2)

        a) Create an encryption key based on the user password string, as
           described in "Algorithm 2: Computing an encryption key".
        b) Encrypt the 32-byte padding string shown in step (a) of
           "Algorithm 2: Computing an encryption key", using an RC4 encryption
           function with the encryption key from the preceding step.
        c) Store the result of step (b) as the value of the U entry in the
           encryption dictionary.

        Args:
            key:
            revision: The encryption revision (see PDF standard)
            id1_entry:

        Returns:
            The value

        """
        if revision <= 2:
            return rc4_encrypt(key, _PADDING)

        """
        Algorithm 5: Computing the encryption dictionary’s U (user password) value.

        (Security handlers of revision 3 or greater)

        a) Create an encryption key based on the user password string, as
           described in "Algorithm 2: Computing an encryption key".
        b) Initialize the MD5 hash function and pass the 32-byte padding string
           shown in step (a) of "Algorithm 2:
           Computing an encryption key" as input to this function.
        c) Pass the first element of the file’s file identifier array (the value
           of the ID entry in the document’s trailer
           dictionary; see Table 15) to the hash function and finish the hash.
        d) Encrypt the 16-byte result of the hash, using an RC4 encryption
           function with the encryption key from step (a).
        e) Do the following 19 times: Take the output from the previous
           invocation of the RC4 function and pass it as input to a new
           invocation of the function; use an encryption key generated by
           taking each byte of the original encryption key obtained in
           step (a) and performing an XOR (exclusive or) operation between that
           byte and the single-byte value of the iteration counter (from 1 to 19).
        f) Append 16 bytes of arbitrary padding to the output from the final
           invocation of the RC4 function and store the 32-byte result as the
           value of the U entry in the encryption dictionary.
        """
        u_hash = hashlib.md5(_PADDING)
        u_hash.update(id1_entry)
        rc4_enc = rc4_encrypt(key, u_hash.digest())
        for i in range(1, 20):
            rc4_key = bytes(x ^ i for x in key)
            rc4_enc = rc4_encrypt(rc4_key, rc4_enc)
        return _padding(rc4_enc)

    @staticmethod
    def verify_user_password(
        user_password: bytes,
        revision: int,
        key_size: int,
        owner_password_entry: bytes,
        user_password_entry: bytes,
        permissions: int,
        id1_entry: bytes,
        encrypt_metadata: bool,
    ) -> bytes:
        """
        Algorithm 6: Authenticating the user password.

        a) Perform all but the last step of "Algorithm 4: Computing the
           encryption dictionary’s U (user password) value (Security handlers of
           revision 2)" or "Algorithm 5: Computing the encryption dictionary’s U
           (user password) value (Security handlers of revision 3 or greater)"
           using the supplied password string.
        b) If the result of step (a) is equal to the value of the encryption
           dictionary’s U entry (comparing on the first 16 bytes in the case of
           security handlers of revision 3 or greater), the password supplied is
           the correct user password. The key obtained in step (a) (that is, in
           the first step of "Algorithm 4: Computing the encryption
           dictionary’s U (user password) value
           (Security handlers of revision 2)" or
           "Algorithm 5: Computing the encryption dictionary’s U (user password)
           value (Security handlers of revision 3 or greater)") shall be used
           to decrypt the document.

        Args:
            user_password: The user password as a bytes stream
            revision: The encryption revision (see PDF standard)
            key_size: The size of the key in bits
            owner_password_entry: The owner entry
            user_password_entry: The user entry
            permissions: A set of flags specifying which operations shall be permitted
                when the document is opened with user access. If bit 2 is set to 1,
                all other bits are ignored and all operations are permitted.
                If bit 2 is set to 0, permission for operations are based on the
                values of the remaining flags defined in Table 24.
            id1_entry:
            encrypt_metadata: A boolean indicating if the metadata is encrypted.

        Returns:
            The key

        """
        key = AlgV4.compute_key(
            user_password, revision, key_size, owner_password_entry, permissions, id1_entry, encrypt_metadata
        )
        user_password_value = AlgV4.compute_user_password_value(key, revision, id1_entry)
        if revision >= 3:
            user_password_value = user_password_value[:16]
            user_password_entry = user_password_entry[:16]
        if user_password_value != user_password_entry:
            key = b""
        return key

    @staticmethod
    def verify_owner_password(
        owner_password: bytes,
        revision: int,
        key_size: int,
        owner_password_entry: bytes,
        user_password_entry: bytes,
        permissions: int,
        id1_entry: bytes,
        encrypt_metadata: bool,
    ) -> bytes:
        """
        Algorithm 7: Authenticating the owner password.

        a) Compute an encryption key from the supplied password string, as
           described in steps (a) to (d) of
           "Algorithm 3: Computing the encryption dictionary’s O (owner password)
           value".
        b) (Security handlers of revision 2 only) Decrypt the value of the
           encryption dictionary’s O entry, using an RC4
           encryption function with the encryption key computed in step (a).
           (Security handlers of revision 3 or greater) Do the following 20 times:
           Decrypt the value of the encryption dictionary’s O entry (first iteration)
           or the output from the previous iteration (all subsequent iterations),
           using an RC4 encryption function with a different encryption key at
           each iteration. The key shall be generated by taking the original key
           (obtained in step (a)) and performing an XOR (exclusive or) operation
           between each byte of the key and the single-byte value of the
           iteration counter (from 19 to 0).
        c) The result of step (b) purports to be the user password.
           Authenticate this user password using
           "Algorithm 6: Authenticating the user password".
           If it is correct, the password supplied is the correct owner password.

        Args:
            owner_password:
            revision: The encryption revision (see PDF standard)
            key_size: The size of the key in bits
            owner_password_entry: The owner entry
            user_password_entry: The user entry
            permissions: A set of flags specifying which operations shall be permitted
                when the document is opened with user access. If bit 2 is set to 1,
                all other bits are ignored and all operations are permitted.
                If bit 2 is set to 0, permission for operations are based on the
                values of the remaining flags defined in Table 24.
            id1_entry:
            encrypt_metadata: A boolean indicating if the metadata is encrypted.

        Returns:
            bytes

        """
        rc4_key = AlgV4.compute_owner_password_value_key(owner_password, revision, key_size)

        if revision <= 2:
            user_password = rc4_decrypt(rc4_key, owner_password_entry)
        else:
            user_password = owner_password_entry
            for i in range(19, -1, -1):
                key = bytes(x ^ i for x in rc4_key)
                user_password = rc4_decrypt(key, user_password)
        return AlgV4.verify_user_password(
            user_password,
            revision,
            key_size,
            owner_password_entry,
            user_password_entry,
            permissions,
            id1_entry,
            encrypt_metadata,
        )


class AlgV5:
    @staticmethod
    def verify_owner_password(
        revision: int,
        password: bytes,
        owner_password_value: bytes,
        owner_encryption_value: bytes,
        user_password_value: bytes,
    ) -> bytes:
        """
        Algorithm 3.2a Computing an encryption key.

        To understand the algorithm below, it is necessary to treat the O and U
        strings in the Encrypt dictionary as made up of three sections.
        The first 32 bytes are a hash value (explained below). The next 8 bytes
        are called the Validation Salt. The final 8 bytes are called the Key Salt.

        1. The password string is generated from Unicode input by processing the
           input string with the SASLprep (IETF RFC 4013) profile of
           stringprep (IETF RFC 3454), and then converting to a UTF-8
           representation.
        2. Truncate the UTF-8 representation to 127 bytes if it is longer than
           127 bytes.
        3. Test the password against the owner key by computing the SHA-256 hash
           of the UTF-8 password concatenated with the 8 bytes of owner
           Validation Salt, concatenated with the 48-byte U string. If the
           32-byte result matches the first 32 bytes of the O string, this is
           the owner password.
           Compute an intermediate owner key by computing the SHA-256 hash of
           the UTF-8 password concatenated with the 8 bytes of owner Key Salt,
           concatenated with the 48-byte U string. The 32-byte result is the
           key used to decrypt the 32-byte OE string using AES-256 in CBC mode
           with no padding and an initialization vector of zero.
           The 32-byte result is the file encryption key.
        4. Test the password against the user key by computing the SHA-256 hash
           of the UTF-8 password concatenated with the 8 bytes of user
           Validation Salt. If the 32 byte result matches the first 32 bytes of
           the U string, this is the user password.
           Compute an intermediate user key by computing the SHA-256 hash of the
           UTF-8 password concatenated with the 8 bytes of user Key Salt.
           The 32-byte result is the key used to decrypt the 32-byte
           UE string using AES-256 in CBC mode with no padding and an
           initialization vector of zero. The 32-byte result is the file
           encryption key.
        5. Decrypt the 16-byte Perms string using AES-256 in ECB mode with an
           initialization vector of zero and the file encryption key as the key.
           Verify that bytes 9-11 of the result are the characters ‘a’, ‘d’, ‘b’.
           Bytes 0-3 of the decrypted Perms entry, treated as a little-endian
           integer, are the user permissions.
           They should match the value in the P key.

        Args:
            revision: A number specifying which revision of the standard security
                handler shall be used to interpret this dictionary
            password: The owner password
            owner_password_value: A 32-byte string, based on both the owner and user passwords,
                that shall be used in computing the encryption key and in
                determining whether a valid owner password was entered
            owner_encryption_value:
            user_password_value: A 32-byte string, based on the user password, that shall be
                used in determining whether to prompt the user for a password and,
                if so, whether a valid user or owner password was entered.

        Returns:
            The key

        """
        password = password[:127]
        if (
            AlgV5.calculate_hash(revision, password, owner_password_value[32:40], user_password_value[:48])
            != owner_password_value[:32]
        ):
            return b""
        iv = bytes(0 for _ in range(16))
        tmp_key = AlgV5.calculate_hash(revision, password, owner_password_value[40:48], user_password_value[:48])
        return aes_cbc_decrypt(tmp_key, iv, owner_encryption_value)

    @staticmethod
    def verify_user_password(
        revision: int, password: bytes, user_password_value: bytes, user_encryption_value: bytes
    ) -> bytes:
        """
        See :func:`verify_owner_password`.

        Args:
            revision: A number specifying which revision of the standard security
                handler shall be used to interpret this dictionary
            password: The user password
            user_password_value: A 32-byte string, based on the user password, that shall be
                used in determining whether to prompt the user for a password
                and, if so, whether a valid user or owner password was entered.
            user_encryption_value:

        Returns:
            bytes

        """
        password = password[:127]
        if AlgV5.calculate_hash(revision, password, user_password_value[32:40], b"") != user_password_value[:32]:
            return b""
        iv = bytes(0 for _ in range(16))
        tmp_key = AlgV5.calculate_hash(revision, password, user_password_value[40:48], b"")
        return aes_cbc_decrypt(tmp_key, iv, user_encryption_value)

    @staticmethod
    def calculate_hash(revision: int, password: bytes, salt: bytes, udata: bytes) -> bytes:
        # https://github.com/qpdf/qpdf/blob/main/libqpdf/QPDF_encryption.cc
        k = hashlib.sha256(password + salt + udata).digest()
        if revision < 6:
            return k
        count = 0
        while True:
            count += 1
            k1 = password + k + udata
            e = aes_cbc_encrypt(k[:16], k[16:32], k1 * 64)
            hash_fn = (
                hashlib.sha256,
                hashlib.sha384,
                hashlib.sha512,
            )[sum(e[:16]) % 3]
            k = hash_fn(e).digest()
            if count >= 64 and e[-1] <= count - 32:
                break
        return k[:32]

    @staticmethod
    def verify_perms(
        key: bytes, permissions_value: bytes, permissions: int, encrypt_metadata: bool
    ) -> bool:
        """
        See :func:`verify_owner_password` and :func:`compute_permissions_value`.

        Args:
            key: The owner password
            permissions_value:
            permissions: A set of flags specifying which operations shall be permitted
                when the document is opened with user access.
                If bit 2 is set to 1, all other bits are ignored and all
                operations are permitted.
                If bit 2 is set to 0, permission for operations are based on
                the values of the remaining flags defined in Table 24.
            encrypt_metadata:

        Returns:
            A boolean

        """
        b8 = b"T" if encrypt_metadata else b"F"
        p1 = struct.pack("<I", permissions) + b"\xff\xff\xff\xff" + b8 + b"adb"
        p2 = aes_ecb_decrypt(key, permissions_value)
        return p1 == p2[:12]

    @staticmethod
    def generate_values(
        revision: int,
        user_password: bytes,
        owner_password: bytes,
        key: bytes,
        permissions: int,
        encrypt_metadata: bool,
    ) -> dict[Any, Any]:
        user_password = user_password[:127]
        owner_password = owner_password[:127]
        user_password_value, user_encryption_value = AlgV5.compute_user_password_value(revision, user_password, key)
        owner_password_value, owner_encryption_value = AlgV5.compute_owner_password_value(
            revision, owner_password, key, user_password_value
        )
        permissions_value = AlgV5.compute_permissions_value(key, permissions, encrypt_metadata)
        return {
            "/U": user_password_value,
            "/UE": user_encryption_value,
            "/O": owner_password_value,
            "/OE": owner_encryption_value,
            "/Perms": permissions_value,
        }

    @staticmethod
    def compute_user_password_value(revision: int, password: bytes, key: bytes) -> tuple[bytes, bytes]:
        """
        Algorithm 3.8 Computing the encryption dictionary’s U (user password)
        and UE (user encryption key) values.

        1. Generate 16 random bytes of data using a strong random number generator.
           The first 8 bytes are the User Validation Salt. The second 8 bytes
           are the User Key Salt. Compute the 32-byte SHA-256 hash of the
           password concatenated with the User Validation Salt. The 48-byte
           string consisting of the 32-byte hash followed by the User
           Validation Salt followed by the User Key Salt is stored as the U key.
        2. Compute the 32-byte SHA-256 hash of the password concatenated with
           the User Key Salt. Using this hash as the key, encrypt the file
           encryption key using AES-256 in CBC mode with no padding and an
           initialization vector of zero. The resulting 32-byte string is stored
           as the UE key.

        Args:
            revision:
            password:
            key:

        Returns:
            A tuple (u-value, ue value)

        """
        random_bytes = secrets.token_bytes(16)
        val_salt = random_bytes[:8]
        key_salt = random_bytes[8:]
        user_password_value = AlgV5.calculate_hash(revision, password, val_salt, b"") + val_salt + key_salt

        tmp_key = AlgV5.calculate_hash(revision, password, key_salt, b"")
        iv = bytes(0 for _ in range(16))
        user_encryption_value = aes_cbc_encrypt(tmp_key, iv, key)
        return user_password_value, user_encryption_value

    @staticmethod
    def compute_owner_password_value(
        revision: int, password: bytes, key: bytes, user_password_value: bytes
    ) -> tuple[bytes, bytes]:
        """
        Algorithm 3.9 Computing the encryption dictionary’s O (owner password)
        and OE (owner encryption key) values.

        1. Generate 16 random bytes of data using a strong random number
           generator. The first 8 bytes are the Owner Validation Salt. The
           second 8 bytes are the Owner Key Salt. Compute the 32-byte SHA-256
           hash of the password concatenated with the Owner Validation Salt and
           then concatenated with the 48-byte U string as generated in
           Algorithm 3.8. The 48-byte string consisting of the 32-byte hash
           followed by the Owner Validation Salt followed by the Owner Key Salt
           is stored as the O key.
        2. Compute the 32-byte SHA-256 hash of the password concatenated with
           the Owner Key Salt and then concatenated with the 48-byte U string as
           generated in Algorithm 3.8. Using this hash as the key,
           encrypt the file encryption key using AES-256 in CBC mode with
           no padding and an initialization vector of zero.
           The resulting 32-byte string is stored as the OE key.

        Args:
            revision:
            password:
            key:
            user_password_value: A 32-byte string, based on the user password, that shall be
                used in determining whether to prompt the user for a password
                and, if so, whether a valid user or owner password was entered.

        Returns:
            A tuple (O value, OE value)

        """
        random_bytes = secrets.token_bytes(16)
        val_salt = random_bytes[:8]
        key_salt = random_bytes[8:]
        owner_password_value = (
            AlgV5.calculate_hash(revision, password, val_salt, user_password_value) + val_salt + key_salt
        )
        tmp_key = AlgV5.calculate_hash(revision, password, key_salt, user_password_value[:48])
        iv = bytes(0 for _ in range(16))
        owner_encryption_value = aes_cbc_encrypt(tmp_key, iv, key)
        return owner_password_value, owner_encryption_value

    @staticmethod
    def compute_permissions_value(key: bytes, permissions: int, encrypt_metadata: bool) -> bytes:
        """
        Algorithm 3.10 Computing the encryption dictionary’s Perms
        (permissions) value.

        1. Extend the permissions (contents of the P integer) to 64 bits by
           setting the upper 32 bits to all 1’s.
           (This allows for future extension without changing the format.)
        2. Record the 8 bytes of permission in the bytes 0-7 of the block,
           low order byte first.
        3. Set byte 8 to the ASCII value ' T ' or ' F ' according to the
           EncryptMetadata Boolean.
        4. Set bytes 9-11 to the ASCII characters ' a ', ' d ', ' b '.
        5. Set bytes 12-15 to 4 bytes of random data, which will be ignored.
        6. Encrypt the 16-byte block using AES-256 in ECB mode with an
           initialization vector of zero, using the file encryption key as the
           key. The result (16 bytes) is stored as the Perms string, and checked
           for validity when the file is opened.

        Args:
            key:
            permissions: A set of flags specifying which operations shall be permitted
                when the document is opened with user access. If bit 2 is set to 1,
                all other bits are ignored and all operations are permitted.
                If bit 2 is set to 0, permission for operations are based on the
                values of the remaining flags defined in Table 24.
            encrypt_metadata: A boolean indicating if the metadata is encrypted.

        Returns:
            The perms value

        """
        b8 = b"T" if encrypt_metadata else b"F"
        rr = secrets.token_bytes(4)
        data = struct.pack("<I", permissions) + b"\xff\xff\xff\xff" + b8 + b"adb" + rr
        return aes_ecb_encrypt(key, data)


class PasswordType(IntEnum):
    NOT_DECRYPTED = 0
    USER_PASSWORD = 1
    OWNER_PASSWORD = 2


def _saslprep(password: str) -> str:
    """
    Apply the SASLprep profile (RFC 4013) of stringprep (RFC 3454).

    This normalizes Unicode passwords for PDF 2.0 (AES-256, revision 5/6)
    encryption as required by the PDF specification.

    Args:
        password: The Unicode password string to normalize.

    Returns:
        The SASLprep-normalized string.

    Raises:
        ValueError: If the password contains prohibited characters
            or fails the bidirectional character check.

    """
    # Mapping (RFC 4013 §2.1)
    #    - Map characters in table B.1 to nothing
    #    - Map characters in table C.1.2 (non-ASCII spaces) to U+0020 (SPACE)
    mapped: list[str] = []
    for character in password:
        if stringprep.in_table_b1(character):
            continue  # map to nothing
        if stringprep.in_table_c12(character):
            mapped.append(" ")  # map to SPACE
        else:
            mapped.append(character)
    password = "".join(mapped)

    # Normalization (RFC 4013 §2.2) — Unicode NFKC
    password = unicodedata.normalize("NFKC", password)

    for character in password:
        for check, description in _SASLPREP_PROHIBITED_CHECKS:
            if check(character):
                raise ValueError(
                    f"SASLprep: {description} U+{ord(character):04X}"
                )

    # Bidirectional check (RFC 4013 §2.4, RFC 3454 §6)
    has_r_and_al = False
    has_l = False
    for character in password:
        if stringprep.in_table_d1(character):
            has_r_and_al = True
        if stringprep.in_table_d2(character):
            has_l = True

    if has_r_and_al:
        if has_l:
            raise ValueError(
                "SASLprep: string with RandALCat characters must not "
                "contain LCat characters"
            )
        if not stringprep.in_table_d1(password[0]) or not stringprep.in_table_d1(
            password[-1]
        ):
            raise ValueError(
                "SASLprep: string with RandALCat characters must start "
                "and end with RandALCat characters"
            )

    return password


class EncryptAlgorithm(tuple, Enum):  # type: ignore[type-arg] # noqa: SLOT001
    # V, R, Length
    RC4_40 = (1, 2, 40)
    RC4_128 = (2, 3, 128)
    AES_128 = (4, 4, 128)
    AES_256_R5 = (5, 5, 256)
    AES_256 = (5, 6, 256)


@dataclass
class EncryptionValues:
    owner_password_value: bytes = b""  # /O
    user_password_value: bytes = b""  # /U
    owner_encryption_value: bytes = b""  # /OE
    user_encryption_value: bytes = b""  # /UE
    permissions_value: bytes = b""  # /Perms


def _get_entry(
    dictionary: DictionaryObject,
    key: str,
    *,
    expected_types: tuple[type, ...],
    type_name: str,
    default: Any | None = None,
    required: bool = False,
) -> Any:
    """Fetch an entry of the encryption dictionary, treating null as absent."""
    value = dictionary.get(key, NullObject()).get_object()
    if isinstance(value, NullObject):
        if required:
            raise PdfReadError(f"{key} entry of the encryption dictionary is missing")
        return default
    if not isinstance(value, expected_types):
        raise PdfReadError(f"{key} entry of the encryption dictionary is not a {type_name}")
    return value


def _get_crypt_filter(filters: DictionaryObject, name: str) -> DictionaryObject:
    crypt_filter = filters.get(name, NullObject()).get_object()
    if not isinstance(crypt_filter, DictionaryObject):
        raise PdfReadError(f"Crypt filter {name} is missing from /CF or not a dictionary")
    return crypt_filter


class Encryption:
    """
    Collects and manages parameters for PDF document encryption and decryption.

    Args:
        version: A code specifying the algorithm to be used in encrypting and
           decrypting the document.
        revision: The revision of the standard security handler.
        key_size: The length of the encryption key in bits.
        permissions: A set of flags specifying which operations shall be permitted
           when the document is opened with user access
        entry: The encryption dictionary object.
        encrypt_metadata: Whether to encrypt metadata in the document.
        first_id_entry: The first 16 bytes of the file's original ID.
        stream_filter: The name of the crypt filter that shall be used by default
              when decrypting streams.
        string_filter: The name of the crypt filter that shall be used when decrypting
              all strings in the document.
        embedded_file_filter: The name of the crypt filter that shall be used when
             encrypting embedded file streams that do not have their own
             crypt filter specifier.
        values: Additional encryption parameters.

    """

    def __init__(
        self,
        version: int,
        revision: int,
        key_size: int,
        permissions: int,
        entry: DictionaryObject,
        encrypt_metadata: bool,
        first_id_entry: bytes,
        stream_filter: str,
        string_filter: str,
        embedded_file_filter: str,
        values: EncryptionValues | None,
    ) -> None:
        # §7.6.2, entries common to all encryption dictionaries
        self.version = version  # /V
        self.revision = revision  # /R
        self.key_size = key_size  # /Length, in bits
        self.permissions = (permissions + 0x100000000) % 0x100000000  # /P, maybe < 0
        self.encrypt_metadata = encrypt_metadata  # /EncryptMetadata
        self.id1_entry = first_id_entry
        self.stream_filter = stream_filter  # /StmF
        self.string_filter = string_filter  # /StrF
        self.embedded_file_filter = embedded_file_filter  # /EFF
        self.values: EncryptionValues = values or EncryptionValues()

        self._password_type = PasswordType.NOT_DECRYPTED
        self._key: bytes | None = None
        self._are_permissions_valid: bool = True

    def is_decrypted(self) -> bool:
        return self._password_type != PasswordType.NOT_DECRYPTED

    def encrypt_object(self, obj: PdfObject, idnum: int, generation: int) -> PdfObject:
        # skip calculate key
        if not self._is_encryption_object(obj):
            return obj

        cf = self._make_crypt_filter(idnum, generation)
        return cf.encrypt_object(obj)

    def decrypt_object(self, obj: PdfObject, idnum: int, generation: int, *, strict: bool = True) -> PdfObject:
        # skip calculate key
        if not self._is_encryption_object(obj):
            return obj

        cf = self._make_crypt_filter(idnum, generation)
        return cf.decrypt_object(obj, strict=strict)

    @staticmethod
    def _is_encryption_object(obj: PdfObject) -> bool:
        return isinstance(
            obj,
            (
                ByteStringObject,
                TextStringObject,
                StreamObject,
                ArrayObject,
                DictionaryObject,
            ),
        )

    def _make_crypt_filter(self, idnum: int, generation: int) -> CryptFilter:
        """
        Algorithm 1: Encryption of data using the RC4 or AES algorithms.

        a) Obtain the object number and generation number from the object
           identifier of the string or stream to be encrypted
           (see 7.3.10, "Indirect Objects"). If the string is a direct object,
           use the identifier of the indirect object containing it.
        b) For all strings and streams without crypt filter specifier; treating
           the object number and generation number as binary integers, extend
           the original n-byte encryption key to n + 5 bytes by appending the
           low-order 3 bytes of the object number and the low-order 2 bytes of
           the generation number in that order, low-order byte first.
           (n is 5 unless the value of V in the encryption dictionary is greater
           than 1, in which case n is the value of Length divided by 8.)
           If using the AES algorithm, extend the encryption key an additional
           4 bytes by adding the value “sAlT”, which corresponds to the
           hexadecimal values 0x73, 0x41, 0x6C, 0x54. (This addition is done for
           backward compatibility and is not intended to provide additional
           security.)
        c) Initialize the MD5 hash function and pass the result of step (b) as
           input to this function.
        d) Use the first (n + 5) bytes, up to a maximum of 16, of the output
           from the MD5 hash as the key for the RC4 or AES symmetric key
           algorithms, along with the string or stream data to be encrypted.
           If using the AES algorithm, the Cipher Block Chaining (CBC) mode,
           which requires an initialization vector, is used. The block size
           parameter is set to 16 bytes, and the initialization vector is a
           16-byte random number that is stored as the first 16 bytes of the
           encrypted stream or string.

        Algorithm 3.1a: Encryption of data using the AES-256 algorithm.

        Note: Algorithm 3.1a does not use MD5 key derivation, so AES-256
        encrypted files can be read on FIPS-enabled systems where MD5 is blocked.

        1. Use the 32-byte file encryption key for the AES-256 symmetric key
           algorithm, along with the string or stream data to be encrypted.
           Use the AES algorithm in Cipher Block Chaining (CBC) mode, which
           requires an initialization vector. The block size parameter is set to
           16 bytes, and the initialization vector is a 16-byte random number
           that is stored as the first 16 bytes of the encrypted stream or string.
           The output is the encrypted data to be stored in the PDF file.
        """
        pack1 = (idnum & 0xFFFFFF).to_bytes(3, "little")
        pack2 = (generation & 0xFFFF).to_bytes(2, "little")

        assert self._key
        key = self._key

        # Algorithm 1 (V <= 4): MD5 key derivation. Algorithm 3.1a (V >= 5): key used directly.
        if self.version <= 4:
            n = 5 if self.version == 1 else self.key_size // 8
            key_data = key[:n] + pack1 + pack2
            key_hash = hashlib.md5(key_data)
            rc4_key = key_hash.digest()[: min(n + 5, 16)]

            # for AES-128
            key_hash.update(b"sAlT")
            aes128_key = key_hash.digest()[: min(n + 5, 16)]
        else:
            rc4_key = b""
            aes128_key = b""

        # for AES-256
        aes256_key = key

        # Streams, strings and embedded files usually share one crypt filter; set up each method once.
        crypts: dict[str, CryptBase] = {}
        for method in (self.stream_filter, self.string_filter, self.embedded_file_filter):
            if method not in crypts:
                crypts[method] = self._get_crypt(method, rc4_key, aes128_key, aes256_key)

        return CryptFilter(crypts[self.stream_filter], crypts[self.string_filter], crypts[self.embedded_file_filter])

    @staticmethod
    def _get_crypt(
        method: str, rc4_key: bytes, aes128_key: bytes, aes256_key: bytes
    ) -> CryptBase:
        if method == "/AESV2":
            return CryptAES(aes128_key)
        if method == "/AESV3":
            return CryptAES(aes256_key)
        if method == "/Identity":
            return CryptIdentity()

        return CryptRC4(rc4_key)

    def _encode_password(
        self, password: bytes | str, *, strict: bool = False
    ) -> bytes:
        if isinstance(password, str):
            if self.version >= 5:
                # PDF 2.0 §7.6.4.3.3: AES-256 (R5/R6) requires SASLprep
                # normalization followed by UTF-8 encoding.
                try:
                    password = _saslprep(password)
                except (ValueError, IndexError) as exception:
                    if strict:
                        raise ValueError(
                            f"Password SASLprep normalization failed: {exception}"
                        ) from exception
                    logger_warning(
                        "SASLprep normalization failed, using plain UTF-8: %(err)s",
                        source=__name__,
                        err=str(exception),
                    )
                pwd = password.encode("utf-8")
            else:
                try:
                    pwd = password.encode("latin-1")
                except UnicodeEncodeError:
                    pwd = password.encode("utf-8")
        else:
            pwd = password
        return pwd

    def verify(
        self, password: bytes | str, *, strict: bool = False
    ) -> PasswordType:
        pwd = self._encode_password(password, strict=strict)
        key, rc = self.verify_v4(pwd) if self.version <= 4 else self.verify_v5(pwd)
        if rc != PasswordType.NOT_DECRYPTED:
            self._password_type = rc
            self._key = key
        return rc

    def verify_v4(self, password: bytes) -> tuple[bytes, PasswordType]:
        # verify owner password first
        key = AlgV4.verify_owner_password(
            password,
            self.revision,
            self.key_size,
            self.values.owner_password_value,
            self.values.user_password_value,
            self.permissions,
            self.id1_entry,
            self.encrypt_metadata,
        )
        if key:
            return key, PasswordType.OWNER_PASSWORD
        key = AlgV4.verify_user_password(
            password,
            self.revision,
            self.key_size,
            self.values.owner_password_value,
            self.values.user_password_value,
            self.permissions,
            self.id1_entry,
            self.encrypt_metadata,
        )
        if key:
            return key, PasswordType.USER_PASSWORD
        return b"", PasswordType.NOT_DECRYPTED

    def verify_v5(self, password: bytes) -> tuple[bytes, PasswordType]:
        # verify owner password first
        key = AlgV5.verify_owner_password(
            self.revision,
            password,
            self.values.owner_password_value,
            self.values.owner_encryption_value,
            self.values.user_password_value,
        )
        rc = PasswordType.OWNER_PASSWORD
        if not key:
            key = AlgV5.verify_user_password(
                self.revision, password, self.values.user_password_value, self.values.user_encryption_value
            )
            rc = PasswordType.USER_PASSWORD
        if not key:
            return b"", PasswordType.NOT_DECRYPTED

        # verify Perms
        self._are_permissions_valid = AlgV5.verify_perms(
            key, self.values.permissions_value, self.permissions, self.encrypt_metadata
        )
        if not self._are_permissions_valid:
            logger_warning("ignore '/Perms' verify failed", source=__name__)
        return key, rc

    def write_entry(
        self,
        user_password: str,
        owner_password: str | None,
        *,
        strict: bool = False,
    ) -> DictionaryObject:
        user_pwd = self._encode_password(user_password, strict=strict)
        owner_pwd = (
            self._encode_password(owner_password, strict=strict)
            if owner_password
            else None
        )
        if owner_pwd is None:
            owner_pwd = user_pwd

        if self.version <= 4:
            self.compute_values_v4(user_pwd, owner_pwd)
        else:
            self._key = secrets.token_bytes(self.key_size // 8)
            values = AlgV5.generate_values(
                self.revision, user_pwd, owner_pwd, self._key, self.permissions, self.encrypt_metadata
            )
            self.values.owner_password_value = values["/O"]
            self.values.user_password_value = values["/U"]
            self.values.owner_encryption_value = values["/OE"]
            self.values.user_encryption_value = values["/UE"]
            self.values.permissions_value = values["/Perms"]

        dict_obj = DictionaryObject()
        dict_obj[NameObject("/V")] = NumberObject(self.version)
        dict_obj[NameObject("/R")] = NumberObject(self.revision)
        dict_obj[NameObject("/Length")] = NumberObject(self.key_size)
        dict_obj[NameObject("/P")] = NumberObject(self.permissions)
        dict_obj[NameObject("/Filter")] = NameObject("/Standard")
        # ignore /EncryptMetadata

        dict_obj[NameObject("/O")] = ByteStringObject(self.values.owner_password_value)
        dict_obj[NameObject("/U")] = ByteStringObject(self.values.user_password_value)

        if self.version >= 4:
            # TODO: allow different method
            std_cf = DictionaryObject()
            std_cf[NameObject("/AuthEvent")] = NameObject("/DocOpen")
            std_cf[NameObject("/CFM")] = NameObject(self.stream_filter)
            std_cf[NameObject("/Length")] = NumberObject(self.key_size // 8)
            cf = DictionaryObject()
            cf[NameObject("/StdCF")] = std_cf
            dict_obj[NameObject("/CF")] = cf
            dict_obj[NameObject("/StmF")] = NameObject("/StdCF")
            dict_obj[NameObject("/StrF")] = NameObject("/StdCF")
            # ignore EFF
            # dict_obj[NameObject("/EFF")] = NameObject("/StdCF")

        if self.version >= 5:
            dict_obj[NameObject("/OE")] = ByteStringObject(self.values.owner_encryption_value)
            dict_obj[NameObject("/UE")] = ByteStringObject(self.values.user_encryption_value)
            dict_obj[NameObject("/Perms")] = ByteStringObject(self.values.permissions_value)
        return dict_obj

    def compute_values_v4(self, user_password: bytes, owner_password: bytes) -> None:
        rc4_key = AlgV4.compute_owner_password_value_key(owner_password, self.revision, self.key_size)
        owner_password_value = AlgV4.compute_owner_password_value(rc4_key, user_password, self.revision)

        key = AlgV4.compute_key(
            user_password,
            self.revision,
            self.key_size,
            owner_password_value,
            self.permissions,
            self.id1_entry,
            self.encrypt_metadata,
        )
        user_password_value = AlgV4.compute_user_password_value(key, self.revision, self.id1_entry)

        self._key = key
        self.values.owner_password_value = owner_password_value
        self.values.user_password_value = user_password_value

    @staticmethod
    def read(encryption_entry: DictionaryObject, first_id_entry: bytes) -> "Encryption":
        if encryption_entry.get("/Filter") != "/Standard":
            raise NotImplementedError(
                "only Standard PDF encryption handler is available"
            )
        if "/SubFilter" in encryption_entry:
            raise NotImplementedError("/SubFilter NOT supported")

        stm_filter = "/V2"
        str_filter = "/V2"
        ef_filter = "/V2"

        alg_ver = encryption_entry.get("/V", 0)
        if alg_ver not in (1, 2, 3, 4, 5):
            raise NotImplementedError(f"Encryption V={alg_ver} NOT supported")
        stm_crypt_filter: DictionaryObject | None = None
        if alg_ver >= 4:
            # /CF is only needed to look up named crypt filters;
            # /StmF, /StrF and /EFF default to /Identity.
            filters = encryption_entry.get("/CF", DictionaryObject()).get_object()
            if not isinstance(filters, DictionaryObject):
                raise PdfReadError("/CF entry of the encryption dictionary is not a dictionary")

            stm_filter = _get_entry(
                encryption_entry, "/StmF", expected_types=(str,), type_name="name", default="/Identity"
            )
            str_filter = _get_entry(
                encryption_entry, "/StrF", expected_types=(str,), type_name="name", default="/Identity"
            )
            ef_filter = _get_entry(
                encryption_entry, "/EFF", expected_types=(str,), type_name="name", default=stm_filter
            )

            if stm_filter != "/Identity":
                stm_crypt_filter = _get_crypt_filter(filters, stm_filter)
                stm_filter = _get_entry(
                    stm_crypt_filter, "/CFM", expected_types=(str,), type_name="name", default="/None"
                )
            if str_filter != "/Identity":
                str_filter = _get_entry(
                    _get_crypt_filter(filters, str_filter), "/CFM", expected_types=(str,), type_name="name",
                    default="/None",
                )
            if ef_filter != "/Identity":
                ef_filter = _get_entry(
                    _get_crypt_filter(filters, ef_filter), "/CFM", expected_types=(str,), type_name="name",
                    default="/None",
                )

            allowed_methods = ("/Identity", "/V2", "/AESV2", "/AESV3")
            if stm_filter not in allowed_methods:
                raise NotImplementedError(f"StmF Method {stm_filter} NOT supported!")
            if str_filter not in allowed_methods:
                raise NotImplementedError(f"StrF Method {str_filter} NOT supported!")
            if ef_filter not in allowed_methods:
                raise NotImplementedError(f"EFF Method {ef_filter} NOT supported!")

        alg_rev = int(
            _get_entry(encryption_entry, "/R", expected_types=(int, float), type_name="number", required=True)
        )
        perm_flags = int(
            _get_entry(encryption_entry, "/P", expected_types=(int, float), type_name="number", required=True)
        )
        key_bits = int(
            _get_entry(encryption_entry, "/Length", expected_types=(int, float), type_name="number", default=40)
        )
        if alg_ver == 4 and stm_filter == "/AESV2" and stm_crypt_filter is not None:
            # The crypt-filter /Length is defined in bytes (default 16 for
            # AES-128), but some producers write the bit length instead
            # (e.g. 128); see #4260. A value above 32 can only be a bit
            # length, as no key exceeds 32 bytes, so use it as is.
            cf_length = int(
                _get_entry(stm_crypt_filter, "/Length", expected_types=(int, float), type_name="number", default=16)
            )
            key_bits = cf_length if cf_length > 32 else cf_length * 8
        if key_bits % 8 != 0 or not (40 <= key_bits <= 128 or key_bits == 256):
            # ISO 32000-1:2008, 7.6.2 limits legacy key lengths to 40 to 128 bits
            # in 8-bit increments. ISO 32000-2:2020, 7.6.6 allows 256-bit
            # AESV3 keys. Reject other lengths before they reach cryptography.
            # Restored from #4226 (reverted in #4261): with the crypt-filter
            # /Length now parsed correctly for bits-written files (#4260),
            # legitimate files report 128 bits and pass this check.
            raise PdfReadError(f"Invalid encryption key length: {key_bits} bits")
        encrypt_metadata = encryption_entry.get("/EncryptMetadata", NullObject()).get_object()
        if isinstance(encrypt_metadata, BooleanObject):
            encrypt_metadata = encrypt_metadata.value
        else:
            if not isinstance(encrypt_metadata, NullObject):
                logger_warning(
                    "Ignoring non-boolean /EncryptMetadata entry of the encryption dictionary",
                    source=__name__,
                )
            encrypt_metadata = True
        string_types = (ByteStringObject, TextStringObject)
        empty_string = ByteStringObject()
        values = EncryptionValues(
            owner_password_value=_get_entry(
                encryption_entry, "/O", expected_types=string_types, type_name="string", required=True
            ).original_bytes,
            user_password_value=_get_entry(
                encryption_entry, "/U", expected_types=string_types, type_name="string", required=True
            ).original_bytes,
            owner_encryption_value=_get_entry(
                encryption_entry, "/OE", expected_types=string_types, type_name="string", default=empty_string
            ).original_bytes,
            user_encryption_value=_get_entry(
                encryption_entry, "/UE", expected_types=string_types, type_name="string", default=empty_string
            ).original_bytes,
            permissions_value=_get_entry(
                encryption_entry, "/Perms", expected_types=string_types, type_name="string", default=empty_string
            ).original_bytes,
        )
        return Encryption(
            version=alg_ver,
            revision=alg_rev,
            key_size=key_bits,
            permissions=perm_flags,
            encrypt_metadata=encrypt_metadata,
            first_id_entry=first_id_entry,
            values=values,
            string_filter=str_filter,
            stream_filter=stm_filter,
            embedded_file_filter=ef_filter,
            entry=encryption_entry,  # Dummy entry for the moment; will get removed
        )

    @staticmethod
    def make(
        alg: EncryptAlgorithm, permissions: int, first_id_entry: bytes
    ) -> "Encryption":
        alg_ver, alg_rev, key_bits = alg

        stm_filter, str_filter, ef_filter = "/V2", "/V2", "/V2"

        if alg == EncryptAlgorithm.AES_128:
            stm_filter, str_filter, ef_filter = "/AESV2", "/AESV2", "/AESV2"
        elif alg in (EncryptAlgorithm.AES_256_R5, EncryptAlgorithm.AES_256):
            stm_filter, str_filter, ef_filter = "/AESV3", "/AESV3", "/AESV3"

        return Encryption(
            version=alg_ver,
            revision=alg_rev,
            key_size=key_bits,
            permissions=permissions,
            encrypt_metadata=True,
            first_id_entry=first_id_entry,
            values=None,
            string_filter=str_filter,
            stream_filter=stm_filter,
            embedded_file_filter=ef_filter,
            entry=DictionaryObject(),  # Dummy entry for the moment; will get removed
        )
