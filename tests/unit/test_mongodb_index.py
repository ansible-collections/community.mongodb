from __future__ import (absolute_import, division, print_function)
__metaclass__ = type
import contextlib
import io
import json
import unittest
import sys
import os
from unittest import mock
from ansible.module_utils.testing import patch_module_args
path = os.path.dirname(os.path.realpath(__file__))
path = "{0}/../../plugins/modules".format(path)
sys.path.append(path)
import mongodb_index


def index(name, state):
    return {
        'database': 'test',
        'collection': 'rhys',
        'keys': {name: 1},
        'options': {'name': name},
        'state': state,
    }


class TestMongoDBIndexChanged(unittest.TestCase):

    def run_module(self, indexes, check_mode):
        """Run main() against a server that only has the index 'old'."""
        args = {'indexes': indexes, '_ansible_check_mode': check_mode}
        stdout = io.StringIO()
        with patch_module_args(args), \
                mock.patch.object(mongodb_index, 'pymongo_found', True), \
                mock.patch.object(mongodb_index, 'get_mongodb_client'), \
                mock.patch.object(mongodb_index, 'mongo_auth'), \
                mock.patch.object(mongodb_index, 'index_exists', lambda c, d, col, name: name == 'old'), \
                mock.patch.object(mongodb_index, 'create_index'), \
                mock.patch.object(mongodb_index, 'drop_index'), \
                contextlib.redirect_stdout(stdout), \
                self.assertRaises(SystemExit):
            mongodb_index.main()
        return json.loads(stdout.getvalue())

    def check(self, indexes, changed, created, dropped):
        for check_mode in (False, True):
            with self.subTest(check_mode=check_mode):
                result = self.run_module(indexes, check_mode)
                self.assertEqual(created, result['indexes_created'])
                self.assertEqual(dropped, result['indexes_dropped'])
                self.assertIs(changed, result['changed'])

    def test_changed_when_index_created_before_unchanged_one(self):
        self.check([index('new', 'present'), index('old', 'present')],
                   True, ['test.rhys.new'], [])

    def test_changed_when_index_dropped_before_unchanged_one(self):
        self.check([index('old', 'absent'), index('gone', 'absent')],
                   True, [], ['test.rhys.old'])

    def test_not_changed_when_nothing_to_do(self):
        self.check([index('old', 'present'), index('gone', 'absent')],
                   False, [], [])


if __name__ == '__main__':
    unittest.main()
