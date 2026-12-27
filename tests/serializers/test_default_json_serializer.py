# -*- coding: utf-8 -*-

"""
Copyright 2021 The Dapr Authors
Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at
    http://www.apache.org/licenses/LICENSE-2.0
Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

import datetime
import unittest

from dapr.serializers.json import DefaultJSONSerializer


class DefaultJSONSerializerTests(unittest.TestCase):
    def test_serialize(self):
        serializer = DefaultJSONSerializer()
        fakeDateTime = datetime.datetime(
            year=2020,
            month=1,
            day=1,
            hour=1,
            minute=0,
            second=0,
            microsecond=0,
            tzinfo=datetime.timezone.utc,
        )
        input_dict_obj = {
            'propertyDecimal': 10,
            'propertyStr': 'StrValue',
            'propertyDateTime': fakeDateTime,
        }
        serialized = serializer.serialize(input_dict_obj)
        self.assertEqual(
            serialized,
            b'{"propertyDecimal":10,"propertyStr":"StrValue","propertyDateTime":"2020-01-01T01:00:00Z"}',
        )  # noqa: E501

    def test_serialize_bytes(self):
        serializer = DefaultJSONSerializer()

        # Serialize`bytes data
        serialized = serializer.serialize(b'bytes_data')
        self.assertEqual(b'"Ynl0ZXNfZGF0YQ=="', serialized)

        # Serialize`bytes property
        input_dict_obj = {'propertyBytes': b'bytes_property'}
        serialized = serializer.serialize(input_dict_obj)
        self.assertEqual(serialized, b'{"propertyBytes":"Ynl0ZXNfcHJvcGVydHk="}')

    def test_deserialize(self):
        serializer = DefaultJSONSerializer()
        payload = b'{"propertyDecimal":10,"propertyStr":"StrValue","propertyDateTime":"2020-01-01T01:00:00Z"}'  # noqa: E501

        obj = serializer.deserialize(payload)
        self.assertEqual(obj['propertyDecimal'], 10)
        self.assertEqual(obj['propertyStr'], 'StrValue')
        self.assertTrue(isinstance(obj['propertyDateTime'], datetime.datetime))
        self.assertEqual(
            obj['propertyDateTime'],
            datetime.datetime(
                year=2020,
                month=1,
                day=1,
                hour=1,
                minute=0,
                second=0,
                microsecond=0,
                tzinfo=datetime.timezone.utc,
            ),
        )

    def test_deserialize_string_with_date_prefix(self):
        serializer = DefaultJSONSerializer()
        payload = b'{"note":"2024-01-01 meeting notes","file":"2024/01/01_backup.tar"}'

        obj = serializer.deserialize(payload)
        self.assertEqual(obj['note'], '2024-01-01 meeting notes')
        self.assertEqual(obj['file'], '2024/01/01_backup.tar')

    def test_deserialize_duration_overflow_and_trailing_newline(self):
        serializer = DefaultJSONSerializer()
        payload = b'{"huge":"999999999999h","newline":"1h\\n","valid":"1h30m"}'

        obj = serializer.deserialize(payload)
        self.assertEqual(obj['huge'], '999999999999h')
        self.assertEqual(obj['newline'], '1h\n')
        self.assertEqual(obj['valid'], datetime.timedelta(hours=1, minutes=30))


if __name__ == '__main__':
    unittest.main()
