from django.core.exceptions import ValidationError
from django.forms import Form
from django.test import TestCase

from opencontractserver.shared.fields import NullableJSONField, UTF8JSONFormField


class UTF8JSONFormFieldTests(TestCase):
    def setUp(self):
        self.field = UTF8JSONFormField()

    def test_prepare_value_invalid_json_input(self):
        value = self.field.prepare_value('{"key": "value"}')
        self.assertEqual(value, '"{\\"key\\": \\"value\\"}"')

    def test_prepare_value_valid_json_input(self):
        value = self.field.prepare_value({"key": "value"})
        self.assertEqual(value, '{"key": "value"}')

    def test_prepare_value_non_ascii(self):
        value = self.field.prepare_value({"key": "värde"})
        self.assertEqual(value, '{"key": "värde"}')


class NullableJSONFieldTests(TestCase):
    def setUp(self):
        self.field = NullableJSONField()

    def test_formfield(self):
        form_field = self.field.formfield()
        self.assertIsInstance(form_field, UTF8JSONFormField)

    def test_empty_values(self):
        self.assertIn(None, self.field.empty_values)
        self.assertIn("", self.field.empty_values)
        self.assertIn([], self.field.empty_values)
        self.assertIn({}, self.field.empty_values)

    def test_formfield_rejects_invalid_json(self):
        form_field = self.field.formfield()
        with self.assertRaises(ValidationError):
            form_field.clean("not json")

    def test_formfield_accepts_valid_json(self):
        form_field = self.field.formfield()
        result = form_field.clean('{"key": "value"}')
        self.assertEqual(result, {"key": "value"})


class CustomJSONFieldFormTests(TestCase):
    class TestForm(Form):
        json_field = UTF8JSONFormField(required=False)

    def test_form_with_valid_json(self):
        form = self.TestForm({"json_field": '{"key": "value"}'})
        self.assertTrue(form.is_valid())

    def test_form_with_empty_json(self):
        form = self.TestForm({"json_field": "{}"})
        self.assertTrue(form.is_valid())

    def test_form_with_null_json(self):
        form = self.TestForm({"json_field": ""})
        self.assertTrue(form.is_valid())

    def test_form_with_invalid_json(self):
        form = self.TestForm({"json_field": "not json"})
        self.assertFalse(form.is_valid())
