"""Test the pypdf.actions submodule."""

from io import BytesIO
from typing import Any

import pytest

from pypdf import PdfReader, PdfWriter
from pypdf.actions import JavaScript, PageTrigger
from pypdf.errors import DeprecationError, ParseError
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    is_null_or_none,
)

from . import RESOURCE_ROOT


@pytest.fixture
def pdf_file_writer():
    reader = PdfReader(RESOURCE_ROOT / "crazyones.pdf")
    writer = PdfWriter()
    writer.append_pages_from_reader(reader)
    return writer


def test_add_js(pdf_file_writer):
    with pytest.raises(
        DeprecationError,
        match=(
            r"^add_js is deprecated and was removed in pypdf 7\.0\.0\. "
            r"Use add_open_action instead\.$"
        )
    ):
        pdf_file_writer.add_js("this.print({bUI:true,bSilent:false,bShrinkToFit:true});")


def test_add_open_action(pdf_file_writer):
    pdf_file_writer.add_open_action(JavaScript("this.print({bUI:true,bSilent:false,bShrinkToFit:true});"))

    assert (
        "/Names" in pdf_file_writer.root_object
    ), "add_open_action should add a name catalog in the root object."
    assert (
        "/JavaScript" in pdf_file_writer.root_object["/Names"]
    ), "add_open_action should add a JavaScript name tree under the name catalog."


def test_added_open_action(pdf_file_writer):
    def get_javascript_name() -> Any:
        assert "/Names" in pdf_file_writer.root_object
        assert "/JavaScript" in pdf_file_writer.root_object["/Names"]
        assert "/Names" in pdf_file_writer.root_object["/Names"]["/JavaScript"]
        return pdf_file_writer.root_object["/Names"]["/JavaScript"]["/Names"][
            -2
        ]  # return the key of the most recently added JavaScript

    pdf_file_writer.add_open_action(JavaScript("this.print({bUI:true,bSilent:false,bShrinkToFit:true});"))
    first_js = get_javascript_name()

    pdf_file_writer.add_open_action(JavaScript("this.print({bUI:true,bSilent:false,bShrinkToFit:true});"))
    second_js = get_javascript_name()

    assert (
        first_js != second_js
    ), "add_open_action should add to the previous script in the catalog."


@pytest.mark.parametrize(
    "action_dictionary",
    [
        None,
        NullObject(),
        DictionaryObject(),
    ]
)
def test_page_add_action__with_empty_objects(pdf_file_writer, action_dictionary):
    page = pdf_file_writer.pages[0]

    # Add an open action
    if action_dictionary is not None:
        page[NameObject("/AA")] = action_dictionary
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('This is page ' + this.pageNum);"))
    expected_open = {
        "/O": {
            "/Type": "/Action",
            "/Next": NullObject(),
            "/S": "/JavaScript",
            "/JS": "app.alert('This is page ' + this.pageNum);"
        }
    }
    assert page["/AA"] == expected_open
    page.delete_action(PageTrigger.OPEN)
    assert page.get("/AA") is None

    # Add a close action
    if action_dictionary is not None:
        page[NameObject("/AA")] = action_dictionary
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('This is page ' + this.pageNum);"))
    expected_close = {
        "/C": {
            "/Type": "/Action",
            "/Next": NullObject(),
            "/S": "/JavaScript",
            "/JS": "app.alert('This is page ' + this.pageNum);"
        }
    }
    assert page["/AA"] == expected_close
    page.delete_action(PageTrigger.CLOSE)
    assert page.get("/AA") is None

    # Add an open and close action
    if action_dictionary is not None:
        page[NameObject("/AA")] = action_dictionary
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('This is page ' + this.pageNum);"))
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('This is page ' + this.pageNum);"))
    assert page["/AA"] == expected_open | expected_close
    page.delete_action(PageTrigger.OPEN)
    page.delete_action(PageTrigger.CLOSE)
    assert page.get("/AA") is None


def test_page_add_action__with_existing_array_object__strict():
    writer = PdfWriter(clone_from=RESOURCE_ROOT / "crazyones.pdf", strict=True)
    page = writer.pages[0]

    # Add an open action with an array object as the AA entry
    page[NameObject("/AA")] = ArrayObject()
    with pytest.raises(
        ParseError,
        match=(
            r"^The type in a page object's additional-actions key must be a DictionaryObject: "
            r"received type ArrayObject\.$"
        )
    ):
        page.add_action(PageTrigger.OPEN, JavaScript("app.alert('This is page ' + this.pageNum);"))
    assert page.get("/AA") == ArrayObject()

    # Add a close action with an array object as the AA entry
    with pytest.raises(
            ParseError,
            match=(
                r"^The type in a page object's additional-actions key must be a DictionaryObject: "
                r"received type ArrayObject\.$"
            )
    ):
        page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('This is page ' + this.pageNum);"))
    assert page.get("/AA") == ArrayObject()


def test_page_add_action__with_existing_array_object(pdf_file_writer, caplog):
    page = pdf_file_writer.pages[0]

    # Add an open action with an array object as the AA entry
    page[NameObject("/AA")] = ArrayObject()
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('This is page ' + this.pageNum);"))
    assert caplog.messages == [
        (
            "The type in a page object's additional-actions key must be a DictionaryObject: "
            "received type ArrayObject."
        )
    ]
    assert page.get("/AA") == ArrayObject()

    # Add a close action with an array object as the AA entry
    page[NameObject("/AA")] = ArrayObject()
    caplog.clear()
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('This is page ' + this.pageNum);"))
    assert caplog.messages == [
        (
            "The type in a page object's additional-actions key must be a DictionaryObject: "
            "received type ArrayObject."
        )
    ]
    assert page.get("/AA") == ArrayObject()


def test_page_add_action__edge_cases(pdf_file_writer):
    page = pdf_file_writer.pages[0]

    page[NameObject("/AA")] = DictionaryObject()
    page[NameObject("/AA")][NameObject("/O")] = NameObject("/xyzzy")
    with pytest.raises(
            ParseError,
            match=(
                r"^The type in a page object's additional-actions key must be a DictionaryObject: "
                r"received type NameObject\.$"
            )
    ):
        page.add_action(PageTrigger.OPEN, JavaScript('app.alert("This is page " + this.pageNum);'))
    page.delete_action(PageTrigger.OPEN)
    assert page.get("/AA") is None

    # Add a close action where a non-dictionary object is the entry in the trigger
    page[NameObject("/AA")] = DictionaryObject()
    page[NameObject("/AA")][NameObject("/C")] = NameObject("/xyzzy")
    with pytest.raises(
            ParseError,
            match=(
                r"^The type in a page object's additional-actions key must be a DictionaryObject: "
                r"received type NameObject\.$"
            )
    ):
        page.add_action(PageTrigger.CLOSE, JavaScript('app.alert("This is page " + this.pageNum);'))
    page.delete_action(PageTrigger.CLOSE)
    assert page.get("/AA") is None

    # Add an open action with a pre-existing open action which has an invalid Next entry
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('This is page ' + this.pageNum);"))
    page[NameObject("/AA")][NameObject("/O")][NameObject("/Next")] = NameObject("/xyzzy")
    with pytest.raises(
        TypeError,
        match=(
            r"^An action dictionary’s Next entry must be an Action dictionary or an array of Action dictionaries: "
            r"received type NameObject\.$"
        )
    ):
        page.add_action(PageTrigger.OPEN, JavaScript('app.alert("This is page " + this.pageNum);'))
    page.delete_action(PageTrigger.OPEN)
    assert page.get("/AA") is None

    # Add a close action with a pre-existing open action which has an invalid Next entry
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('This is page ' + this.pageNum);"))
    page[NameObject("/AA")][NameObject("/C")][NameObject("/Next")] = NameObject("/xyzzy")
    with pytest.raises(
            TypeError,
            match=(
                r"^An action dictionary’s Next entry must be an Action dictionary or an array of Action dictionaries: "
                r"received type NameObject\.$"
            )
    ):
        page.add_action(PageTrigger.CLOSE, JavaScript('app.alert("This is page " + this.pageNum);'))
    page.delete_action(PageTrigger.CLOSE)
    assert page.get("/AA") is None


def test_page_add_action__next_is_null(pdf_file_writer):
    page = pdf_file_writer.pages[0]

    # Add an open action with a pre-existing open action which has a Next key with a NullObject value
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('This is page ' + this.pageNum);"))
    page[NameObject("/AA")][NameObject("/O")][NameObject("/Next")] = NullObject()
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('This is page ' + this.pageNum);"))
    expected = {
        "/O": {
            "/Type": "/Action",
            "/Next": {
                "/Type": "/Action",
                "/Next": NullObject(),
                "/S": "/JavaScript",
                "/JS": "app.alert('This is page ' + this.pageNum);"
            },
            "/S": "/JavaScript",
            "/JS": "app.alert('This is page ' + this.pageNum);"
        }
    }
    assert page["/AA"] == expected
    page.delete_action(PageTrigger.OPEN)
    assert page.get("/AA") is None

    # Add a close action with a pre-existing open action which has a Next key with a NullObject value
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('This is page ' + this.pageNum);"))
    page[NameObject("/AA")][NameObject("/C")][NameObject("/Next")] = NullObject()
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('This is page ' + this.pageNum);"))
    expected = {
        "/C": {
            "/Type": "/Action",
            "/Next": {
                "/Type": "/Action",
                "/Next": NullObject(),
                "/S": "/JavaScript",
                "/JS": "app.alert('This is page ' + this.pageNum);"
            },
            "/S": "/JavaScript",
            "/JS": "app.alert('This is page ' + this.pageNum);"
        }
    }
    assert page["/AA"] == expected
    page.delete_action(PageTrigger.CLOSE)
    assert page.get("/AA") is None


def test_page_add_action__multiple(pdf_file_writer, caplog):
    page = pdf_file_writer.pages[0]

    # Add two open actions without a pre-existing action dictionary
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Page opened 1');"))
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Page opened 2');"))
    expected = {
        "/O": {
            "/Type": "/Action",
            "/Next": {
                "/Type": "/Action",
                "/Next": NullObject(),
                "/S": "/JavaScript",
                "/JS": "app.alert('Page opened 2');"
            },
            "/S": "/JavaScript",
            "/JS": "app.alert('Page opened 1');"
        },
    }
    assert page["/AA"] == expected
    page.delete_action(PageTrigger.OPEN)
    assert page.get("/AA") is None

    # Add two close actions without a pre-existing action dictionary
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('Page closed 1');"))
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('Page closed 2');"))
    expected = {
        "/C": {
            "/Type": "/Action",
            "/Next":
                {
                    "/Type": "/Action",
                    "/Next": NullObject(),
                    "/S": "/JavaScript",
                    "/JS": "app.alert('Page closed 2');"
                },
            "/S": "/JavaScript",
            "/JS": "app.alert('Page closed 1');"
        },
    }
    assert page["/AA"] == expected
    page.delete_action(PageTrigger.CLOSE)
    assert page.get("/AA") is None

    # Add identical open actions to create a cycle
    action = JavaScript("app.alert('Page opened');")
    page.add_action(PageTrigger.OPEN, action)
    page.add_action(PageTrigger.OPEN, action)
    page.add_action(PageTrigger.OPEN, action)
    assert caplog.messages[0].startswith("Detected cycle in the action tree")
    page.delete_action(PageTrigger.OPEN)
    assert page.get("/AA") is None


def test_page_add_action__with_existing_array(pdf_file_writer):
    page = pdf_file_writer.pages[0]

    # The trigger events take dictionary values, not arrays, so first add an action on which to attach the array
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Action to attach an array of actions');"))
    page[NameObject("/AA")][NameObject("/O")][NameObject("/Next")] = ArrayObject(
        [JavaScript("app.alert('Array of actions element 1';)"), JavaScript("app.alert('Array of actions element 2';)")]
    )
    expected = {
        "/O": {
            "/Type": "/Action",
            "/Next": [
                {
                    "/Type": "/Action",
                    "/Next": NullObject(),
                    "/S": "/JavaScript",
                    "/JS": "app.alert('Array of actions element 1';)"
                },
                {
                    "/Type": "/Action",
                    "/Next": NullObject(),
                    "/S": "/JavaScript",
                    "/JS": "app.alert('Array of actions element 2';)"
                }
            ],
            "/S": "/JavaScript",
            "/JS": "app.alert('Action to attach an array of actions');"
        }
    }
    assert page["/AA"] == expected
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Test when an array of actions is present');"))
    expected = {
        "/O": {
            "/Type": "/Action",
            "/Next": [
                {
                    "/Type": "/Action",
                    "/Next": NullObject(),
                    "/S": "/JavaScript",
                    "/JS": "app.alert('Array of actions element 1';)"
                },
                {
                    "/Type": "/Action",
                    "/Next": {
                        "/Type": "/Action",
                        "/Next": NullObject(),
                        "/S": "/JavaScript",
                        "/JS": "app.alert('Test when an array of actions is present');"
                    },
                    "/S": "/JavaScript",
                    "/JS": "app.alert('Array of actions element 2';)"
                }
            ],
            "/S": "/JavaScript",
            "/JS": "app.alert('Action to attach an array of actions');"
        }
    }
    assert page["/AA"] == expected
    page.delete_action(PageTrigger.OPEN)
    assert page.get("/AA") is None


def test_page_add_action__chaining_with_dictionary(pdf_file_writer):
    page = pdf_file_writer.pages[0]

    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('First action');"))
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Second action');"))
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Third action');"))

    # Verify the chain is correct
    aa = page["/AA"]
    first_action = aa[NameObject("/O")]
    second_action = first_action[NameObject("/Next")]
    third_action = second_action[NameObject("/Next")]

    assert first_action[NameObject("/JS")] == "app.alert('First action');"
    assert second_action[NameObject("/JS")] == "app.alert('Second action');"
    assert third_action[NameObject("/JS")] == "app.alert('Third action');"
    assert is_null_or_none(third_action[NameObject("/Next")])


def test_page_add_action__chaining_with_array(pdf_file_writer):
    page = pdf_file_writer.pages[0]

    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('First action');"))
    action1_in_array = JavaScript("app.alert('Array action 1');")
    action2_in_array = JavaScript("app.alert('Array action 2');")

    # Create intermediate dict that will be /Next of the array
    intermediate_dict = JavaScript("app.alert('Intermediate dict');")
    action2_in_array[NameObject("/Next")] = intermediate_dict

    # Set the first action's /Next to an array
    page[NameObject("/AA")][NameObject("/O")][NameObject("/Next")] = ArrayObject([action1_in_array, action2_in_array])

    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Final action');"))

    # Verify the structure
    aa = page["/AA"]
    first_action = aa[NameObject("/O")]
    next_array = first_action[NameObject("/Next")]

    assert isinstance(next_array, ArrayObject)
    assert len(next_array) == 2
    # The last element of array has the intermediate dict as /Next
    last_array_element = next_array[-1]
    intermediate = last_array_element[NameObject("/Next")]
    # The intermediate dict has the final action as /Next
    final_action = intermediate[NameObject("/Next")]

    assert final_action[NameObject("/JS")] == "app.alert('Final action');"


def test_page_add_action__chaining_with_indirect_action():
    """
    This test ensures that a page action stored as an indirect object can be
    extended after a round-trip through a file, and stays indirect.
    """
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    first = JavaScript("app.alert('First action');")
    page[NameObject("/AA")] = DictionaryObject({NameObject("/O"): writer._add_object(first)})

    buffer = BytesIO()
    writer.write(buffer)
    buffer.seek(0)

    page = PdfReader(buffer).pages[0]
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Second action');"))

    first_action = page["/AA"].get("/O")
    assert isinstance(first_action, IndirectObject)
    assert first_action["/Next"]["/JS"] == "app.alert('Second action');"


def test_page_add_action__chaining_with_indirect_next():
    """An indirect /Next entry can be extended and cloned into a writer."""
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    first_action = JavaScript("app.alert('First action');")
    second_action = JavaScript("app.alert('Second action');")
    first_action[NameObject("/Next")] = writer._add_object(second_action)
    page[NameObject("/AA")] = DictionaryObject({NameObject("/O"): first_action})

    buffer = BytesIO()
    writer.write(buffer)
    buffer.seek(0)

    page = PdfReader(buffer).pages[0]
    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Third action');"))

    output = PdfWriter()
    output.add_page(page)
    buffer = BytesIO()
    output.write(buffer)
    buffer.seek(0)

    chain = PdfReader(buffer).pages[0]["/AA"]["/O"]
    assert chain["/JS"] == "app.alert('First action');"
    assert chain["/Next"]["/JS"] == "app.alert('Second action');"
    assert chain["/Next"]["/Next"]["/JS"] == "app.alert('Third action');"


@pytest.mark.parametrize(
    "action_dictionary",
    [
        None,
        DictionaryObject(),
    ]
)
def test_page_delete_action(pdf_file_writer, action_dictionary):
    page = pdf_file_writer.pages[0]

    if action_dictionary is not None:
        page[NameObject("/AA")] = action_dictionary

    page.delete_action(PageTrigger(PageTrigger.OPEN))
    if action_dictionary is None:
        assert page.get("/AA") is None
    else:
        assert page.get("/AA") == action_dictionary

    page.delete_action(PageTrigger.CLOSE)
    if action_dictionary is None:
        assert page.get("/AA") is None
    else:
        assert page.get("/AA") == DictionaryObject()

    page.add_action(PageTrigger.OPEN, JavaScript("app.alert('Page opened');"))
    page.add_action(PageTrigger.CLOSE, JavaScript("app.alert('Page closed');"))
    expected_open = {
        "/O": {
            "/Type": "/Action",
            "/Next": NullObject(),
            "/S": "/JavaScript",
            "/JS": "app.alert('Page opened');"
        }
    }
    expected_close = {
        "/C": {
            "/Type": "/Action",
            "/Next": NullObject(),
            "/S": "/JavaScript",
            "/JS": "app.alert('Page closed');"
        }
    }
    assert page["/AA"] == expected_open | expected_close
    page.delete_action(PageTrigger.OPEN)
    assert page["/AA"] == expected_close
    # Redundantly delete again, for coverage
    page.delete_action(PageTrigger.OPEN)
    assert page["/AA"] == expected_close
    page.delete_action(PageTrigger.CLOSE)
    assert page.get("/AA") is None
