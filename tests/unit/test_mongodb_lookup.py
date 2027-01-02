# -*- coding: utf-8 -*-
# Copyright: Ansible Project
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import (absolute_import, division, print_function)

__metaclass__ = type

import datetime
import unittest

from bson import BSON
from bson.codec_options import CodecOptions

from ansible_collections.community.mongodb.plugins.lookup.mongodb import LookupModule


class TestMongoDBLookupDatetime(unittest.TestCase):

    def test_convert_datetime_to_epoch(self):
        # Encode once and decode using the driver's documented timezone options.
        document = BSON.encode({'timestamps': [datetime.datetime(1970, 1, 1, 0, 0, 1, 500000)]})
        lookup = LookupModule()
        for options in (
            CodecOptions(),
            CodecOptions(tz_aware=True),
            CodecOptions(tz_aware=True, tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30))),
        ):
            with self.subTest(options=options):
                decoded = document.decode(codec_options=options)
                self.assertEqual(lookup.convert_mongo_result_to_valid_json(decoded), {'timestamps': [1.5]})
