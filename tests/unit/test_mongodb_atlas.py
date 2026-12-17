# -*- coding: utf-8 -*-
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)
"""Unit tests for the MongoDB Atlas modules.

The Atlas modules only talk to the Atlas Administration API at
https://cloud.mongodb.com, which needs a paid account. mongodb-atlas-local
only provides a database (mongod + mongot), not that API, so it can't be
used here. Instead, ``FakeAtlas`` replaces ``fetch_url`` with an in-memory
emulation of the endpoints the modules use, and each test runs a module's
``main()`` end to end against it.

``FakeAtlas`` copies these behaviours of the real API and ``fetch_url``:

* Digest auth (``url_username``/``url_password``) or an OAuth2 Bearer token
  from ``/api/oauth/token``; anything else gets HTTP 401.
* Database users are never returned with their password.
* The IP access list POST takes a JSON array.
* Cluster DELETE returns 202, other DELETEs return 204.
* On HTTP errors ``fetch_url`` returns the ``HTTPError`` as the response,
  with its body already read into ``info['body']``, so reading the response
  again gives ``b''``.

See https://github.com/ansible-collections/community.mongodb/issues/744
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import base64
import contextlib
import io
import json
import uuid

try:
    from urllib.parse import unquote, urlsplit, parse_qs
except ImportError:  # pragma: no cover
    from urllib import unquote
    from urlparse import urlsplit, parse_qs

import pytest
from unittest import mock

from ansible.module_utils.testing import patch_module_args

from ansible_collections.community.mongodb.plugins.module_utils import mongodb_atlas
from ansible_collections.community.mongodb.plugins.modules import (
    mongodb_atlas_cluster,
    mongodb_atlas_federation_role_mapping,
    mongodb_atlas_ldap_user,
    mongodb_atlas_oidc_user,
    mongodb_atlas_org_invite,
    mongodb_atlas_user,
    mongodb_atlas_whitelist,
)

API_USER = "public-key"
API_PASSWORD = "private-key"
SA_ID = "mdb_sa_id_123"
SA_SECRET = "mdb_sa_sk_456"
GROUP_ID = "5f1e0000aaaabbbbccccdddd"
ORG_ID = "5f1e0000111122223333444"
FED_ID = "5f1e0000999988887777666"


class FakeResponse(object):
    def __init__(self, body):
        self._body = body

    def read(self):
        body, self._body = self._body, b""
        return body


class FakeHTTPError(FakeResponse):
    """What fetch_url returns on HTTP errors: body already consumed."""

    def __init__(self):
        super(FakeHTTPError, self).__init__(b"")


class FakeAtlas(object):
    """In-memory emulation of the Atlas Administration API endpoints used by the modules."""

    def __init__(self):
        self.token = "bearer-" + uuid.uuid4().hex
        self.users = {}           # (group_id, db, username) -> doc
        self.clusters = {}        # (group_id, name) -> doc
        self.access_list = {}     # (group_id, cidr) -> doc
        self.role_mappings = {}   # id -> doc
        self.org_users = {}       # org_id -> [doc]
        self.invites = {}         # id -> doc
        self.calls = []
        self.fail_with = None     # (status, reason) to force an error

    # -- helpers ---------------------------------------------------------
    @property
    def writes(self):
        return [c for c in self.calls if c[0] in ("POST", "PATCH", "PUT", "DELETE") and "/oauth/" not in c[1]]

    @staticmethod
    def _ok(status, body=None):
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        return FakeResponse(raw), {"status": status, "msg": "OK", "url": ""}

    @staticmethod
    def _err(status, reason, detail=None):
        body = {"error": status, "reason": reason}
        if detail:
            body["detail"] = detail
        return FakeHTTPError(), {
            "status": status,
            "msg": "HTTP Error %d: %s" % (status, reason),
            "body": json.dumps(body).encode("utf-8"),
            "url": "",
        }

    def _authorised(self, module, headers):
        if headers.get("Authorization") == "Bearer " + self.token:
            return True
        params = module.params
        return params.get("url_username") == API_USER and params.get("url_password") == API_PASSWORD

    @staticmethod
    def _public_user(doc):
        return dict((k, v) for k, v in doc.items() if k != "password")

    # -- fetch_url replacement -------------------------------------------
    def fetch_url(self, module, url, data=None, headers=None, method=None, **kwargs):
        method = method or ("POST" if data else "GET")
        headers = headers or {}
        split = urlsplit(url)
        segs = [unquote(s) for s in split.path.strip("/").split("/")]
        is_oauth = segs[:2] == ["api", "oauth"]
        body = json.loads(data) if data and not is_oauth else data
        self.calls.append((method, url, body, dict(headers)))

        if is_oauth:
            expected = "Basic " + base64.b64encode(
                ("%s:%s" % (SA_ID, SA_SECRET)).encode("utf-8")).decode("utf-8")
            if headers.get("Authorization") != expected:
                return self._err(401, "Unauthorized")
            return self._ok(200, {"access_token": self.token, "token_type": "Bearer", "expires_in": 3600})

        if not self._authorised(module, headers):
            return self._err(401, "Unauthorized", "You are not authorized for this resource.")
        if self.fail_with:
            return self._err(*self.fail_with)

        if segs[:2] != ["api", "atlas"]:
            return self._err(404, "Not Found")
        segs = segs[3:]  # drop api/atlas/<version>

        if segs[0] == "groups":
            return self._group(segs[1], segs[2:], method, body)
        if segs[0] == "orgs":
            return self._org(segs[1], segs[2:], method, body, parse_qs(split.query))
        if segs[0] == "federationSettings":
            return self._role_mappings(segs[4:], method, body)
        return self._err(404, "Not Found")

    def _group(self, gid, segs, method, body):
        kind = segs[0]
        if kind == "databaseUsers":
            if len(segs) == 1 and method == "POST":
                key = (gid, body["databaseName"], body["username"])
                if key in self.users:
                    return self._err(409, "Conflict", "USER_ALREADY_EXISTS")
                self.users[key] = dict(body, groupId=gid)
                return self._ok(201, self._public_user(self.users[key]))
            key = (gid, segs[1], segs[2])
            if key not in self.users:
                return self._err(404, "Not Found", "USERNAME_NOT_FOUND")
            if method == "GET":
                return self._ok(200, self._public_user(self.users[key]))
            if method == "PATCH":
                self.users[key].update(body)
                return self._ok(200, self._public_user(self.users[key]))
            if method == "DELETE":
                del self.users[key]
                return self._ok(204)
        if kind == "clusters":
            if len(segs) == 1 and method == "POST":
                self.clusters[(gid, body["name"])] = dict(body, groupId=gid, stateName="CREATING")
                return self._ok(201, self.clusters[(gid, body["name"])])
            key = (gid, segs[1])
            if key not in self.clusters:
                return self._err(404, "Not Found", "CLUSTER_NOT_FOUND")
            if method == "GET":
                return self._ok(200, self.clusters[key])
            if method == "PATCH":
                self.clusters[key].update(body)
                return self._ok(200, self.clusters[key])
            if method == "DELETE":
                del self.clusters[key]
                return self._ok(202, {})
        if kind == "whitelist":
            if len(segs) == 1 and method == "POST":
                assert isinstance(body, list), "access list POST must be a JSON array"
                for entry in body:
                    self.access_list[(gid, entry["cidrBlock"])] = dict(entry, groupId=gid)
                return self._ok(201, {"results": list(self.access_list.values())})
            key = (gid, segs[1])
            if key not in self.access_list:
                return self._err(404, "Not Found", "ATLAS_NETWORK_PERMISSION_ENTRY_NOT_FOUND")
            if method == "GET":
                return self._ok(200, self.access_list[key])
            if method == "DELETE":
                del self.access_list[key]
                return self._ok(204)
        return self._err(404, "Not Found")

    def _org(self, org_id, segs, method, body, query):
        if segs == ["users"]:
            return self._ok(200, {"results": self.org_users.get(org_id, []), "totalCount": len(self.org_users.get(org_id, []))})
        if segs[0] == "invites":
            if len(segs) == 1 and method == "GET":
                return self._ok(200, [i for i in self.invites.values() if i["orgId"] == org_id])
            if len(segs) == 1 and method == "POST":
                invite_id = uuid.uuid4().hex[:24]
                self.invites[invite_id] = dict(body, id=invite_id, orgId=org_id)
                return self._ok(201, self.invites[invite_id])
            if method == "DELETE" and segs[1] in self.invites:
                del self.invites[segs[1]]
                return self._ok(204)
        return self._err(404, "Not Found")

    def _role_mappings(self, segs, method, body):
        if len(segs) == 1:
            if method == "GET":
                return self._ok(200, {"results": list(self.role_mappings.values())})
            if method == "POST":
                mapping_id = uuid.uuid4().hex[:24]
                self.role_mappings[mapping_id] = dict(body, id=mapping_id)
                return self._ok(200, self.role_mappings[mapping_id])
        mapping_id = segs[1]
        if mapping_id not in self.role_mappings:
            return self._err(404, "Not Found")
        if method == "PUT":
            self.role_mappings[mapping_id] = dict(body, id=mapping_id)
            return self._ok(200, self.role_mappings[mapping_id])
        if method == "DELETE":
            del self.role_mappings[mapping_id]
            return self._ok(204)
        return self._err(404, "Not Found")


@pytest.fixture
def atlas():
    fake = FakeAtlas()
    with mock.patch.object(mongodb_atlas, "fetch_url", side_effect=fake.fetch_url), \
            mock.patch.object(mongodb_atlas_org_invite, "fetch_url", side_effect=fake.fetch_url):
        yield fake


def run(module, args, check_mode=False):
    """Run a module's main() and return its JSON result."""
    if check_mode:
        args = dict(args, _ansible_check_mode=True)
    stdout = io.StringIO()
    with patch_module_args(args), contextlib.redirect_stdout(stdout):
        with pytest.raises(SystemExit):
            module.main()
    return json.loads(stdout.getvalue())


DIGEST = {"api_username": API_USER, "api_password": API_PASSWORD}
BEARER = {"service_account_id": SA_ID, "service_account_secret": SA_SECRET}


# ---------------------------------------------------------------------------
# mongodb_atlas_user
# ---------------------------------------------------------------------------
USER = dict(DIGEST, group_id=GROUP_ID, username="testuser", password="testpass",
            roles=[{"database_name": "test", "role_name": "read"}])


def test_user_create_update_delete(atlas):
    result = run(mongodb_atlas_user, USER)
    assert result["changed"] is True
    assert atlas.users[(GROUP_ID, "admin", "testuser")]["roles"] == [{"databaseName": "test", "roleName": "read"}]
    assert atlas.writes[-1][0] == "POST"
    assert atlas.writes[-1][1] == "https://cloud.mongodb.com/api/atlas/v1.0/groups/%s/databaseUsers" % GROUP_ID

    # idempotent
    writes = len(atlas.writes)
    result = run(mongodb_atlas_user, USER)
    assert result["changed"] is False
    assert len(atlas.writes) == writes

    # update roles
    updated = dict(USER, roles=USER["roles"] + [{"database_name": "test2", "role_name": "read"}])
    result = run(mongodb_atlas_user, updated)
    assert result["changed"] is True
    assert atlas.writes[-1][0] == "PATCH"
    assert len(atlas.users[(GROUP_ID, "admin", "testuser")]["roles"]) == 2
    assert "roles" in result["diff"]["after"]

    # delete, then delete again is a no-op
    result = run(mongodb_atlas_user, dict(USER, state="absent"))
    assert result["changed"] is True
    assert atlas.users == {}
    result = run(mongodb_atlas_user, dict(USER, state="absent"))
    assert result["changed"] is False


def test_user_old_parameter_names(atlas):
    args = {"apiUsername": API_USER, "apiPassword": API_PASSWORD, "groupId": GROUP_ID,
            "username": "testuser", "password": "testpass",
            "roles": [{"databaseName": "test", "roleName": "read"}]}
    assert run(mongodb_atlas_user, args)["changed"] is True
    assert run(mongodb_atlas_user, USER)["changed"] is False


def test_user_check_mode_makes_no_changes(atlas):
    result = run(mongodb_atlas_user, USER, check_mode=True)
    assert result["changed"] is True
    assert atlas.users == {}

    run(mongodb_atlas_user, USER)
    writes = len(atlas.writes)
    updated = dict(USER, roles=[{"database_name": "test", "role_name": "readWrite"}])
    assert run(mongodb_atlas_user, updated, check_mode=True)["changed"] is True
    assert run(mongodb_atlas_user, dict(USER, state="absent"), check_mode=True)["changed"] is True
    assert len(atlas.writes) == writes
    assert atlas.users[(GROUP_ID, "admin", "testuser")]["roles"] == [{"databaseName": "test", "roleName": "read"}]


def test_user_bad_credentials_fail_cleanly(atlas):
    result = run(mongodb_atlas_user, dict(USER, api_password="wrong"))
    assert result["failed"] is True
    assert "401" in result["msg"]
    assert "Unauthorized" in result["msg"]


def test_user_api_error_on_create_is_reported(atlas):
    atlas.fail_with = (409, "Conflict", "USER_ALREADY_EXISTS")
    result = run(mongodb_atlas_user, USER)
    assert result["failed"] is True
    assert "409" in result["msg"]
    assert "USER_ALREADY_EXISTS" in result["msg"]


# ---------------------------------------------------------------------------
# mongodb_atlas_ldap_user
# ---------------------------------------------------------------------------
LDAP_USER = dict(DIGEST, group_id=GROUP_ID, username="CN=dbas,DC=example,DC=com",
                 roles=[{"database_name": "admin", "role_name": "atlasAdmin"}])


def test_ldap_user_create_idempotent_delete(atlas):
    assert run(mongodb_atlas_ldap_user, LDAP_USER)["changed"] is True
    doc = atlas.users[(GROUP_ID, "admin", "CN=dbas,DC=example,DC=com")]
    assert doc["ldapAuthType"] == "GROUP"
    # username contains '=' and ',' and must be URL-encoded in the path
    assert run(mongodb_atlas_ldap_user, LDAP_USER)["changed"] is False
    assert "CN%3Ddbas%2CDC%3Dexample%2CDC%3Dcom" in atlas.calls[-1][1]
    assert run(mongodb_atlas_ldap_user, dict(LDAP_USER, state="absent"))["changed"] is True
    assert atlas.users == {}


# ---------------------------------------------------------------------------
# mongodb_atlas_oidc_user (API v2, Bearer or Digest)
# ---------------------------------------------------------------------------
OIDC_USER = dict(group_id=GROUP_ID, username="okta/dbas",
                 roles=[{"database_name": "admin", "role_name": "readAnyDatabase"}])


@pytest.mark.parametrize("auth", [BEARER, DIGEST], ids=["bearer", "digest"])
def test_oidc_user_create_idempotent_delete(atlas, auth):
    args = dict(OIDC_USER, **auth)
    assert run(mongodb_atlas_oidc_user, args)["changed"] is True
    assert (GROUP_ID, "$external", "okta/dbas") in atlas.users
    method, url, _body, headers = atlas.writes[-1]
    assert url == "https://cloud.mongodb.com/api/atlas/v2/groups/%s/databaseUsers" % GROUP_ID
    assert headers["Accept"] == "application/vnd.atlas.%s+json" % mongodb_atlas.ATLAS_API_V2_VERSION
    if auth is BEARER:
        assert headers["Authorization"] == "Bearer " + atlas.token

    assert run(mongodb_atlas_oidc_user, args)["changed"] is False
    assert run(mongodb_atlas_oidc_user, dict(args, state="absent"))["changed"] is True
    assert atlas.users == {}


def test_oidc_user_requires_credentials(atlas):
    result = run(mongodb_atlas_oidc_user, OIDC_USER)
    assert result["failed"] is True
    assert "must be provided" in result["msg"]


def test_oidc_user_bad_service_account_fails(atlas):
    result = run(mongodb_atlas_oidc_user, dict(OIDC_USER, service_account_id=SA_ID, service_account_secret="nope"))
    assert result["failed"] is True
    assert "Bearer token" in result["msg"]


# ---------------------------------------------------------------------------
# mongodb_atlas_whitelist
# ---------------------------------------------------------------------------
ACCESS = dict(DIGEST, group_id=GROUP_ID, cidr_block="192.168.0.0/24", comment="test")


def test_whitelist_create_update_delete(atlas):
    assert run(mongodb_atlas_whitelist, ACCESS)["changed"] is True
    assert atlas.writes[-1][2] == [{"cidrBlock": "192.168.0.0/24", "comment": "test"}]
    assert run(mongodb_atlas_whitelist, ACCESS)["changed"] is False
    # the CIDR's '/' must be URL-encoded in the path
    assert atlas.calls[-1][1].endswith("/whitelist/192.168.0.0%2F24")

    result = run(mongodb_atlas_whitelist, dict(ACCESS, comment="changed"))
    assert result["changed"] is True
    assert atlas.access_list[(GROUP_ID, "192.168.0.0/24")]["comment"] == "changed"

    assert run(mongodb_atlas_whitelist, dict(ACCESS, state="absent"))["changed"] is True
    assert atlas.access_list == {}
    assert run(mongodb_atlas_whitelist, dict(ACCESS, state="absent"))["changed"] is False


# ---------------------------------------------------------------------------
# mongodb_atlas_cluster
# ---------------------------------------------------------------------------
CLUSTER = dict(DIGEST, group_id=GROUP_ID, name="test-cluster", mongo_db_major_version="7.0",
               provider_settings={"provider_name": "AWS", "region_name": "EU_CENTRAL_1",
                                  "instance_size_name": "M10"},
               disk_size_gb=10, provider_backup_enabled=False, pit_enabled=False)


def test_cluster_create_update_delete(atlas):
    result = run(mongodb_atlas_cluster, CLUSTER)
    assert result["changed"] is True
    doc = atlas.clusters[(GROUP_ID, "test-cluster")]
    assert doc["providerSettings"]["instanceSizeName"] == "M10"
    assert doc["mongoDBMajorVersion"] == "7.0"
    assert doc["replicationFactor"] == 3

    assert run(mongodb_atlas_cluster, CLUSTER)["changed"] is False

    result = run(mongodb_atlas_cluster, dict(CLUSTER, disk_size_gb=20))
    assert result["changed"] is True
    assert atlas.writes[-1][0] == "PATCH"
    assert atlas.clusters[(GROUP_ID, "test-cluster")]["diskSizeGB"] == 20

    # Atlas answers a cluster DELETE with 202 Accepted
    assert run(mongodb_atlas_cluster, dict(CLUSTER, state="absent"))["changed"] is True
    assert atlas.clusters == {}


def test_cluster_check_mode_makes_no_changes(atlas):
    assert run(mongodb_atlas_cluster, CLUSTER, check_mode=True)["changed"] is True
    assert atlas.clusters == {}
    assert atlas.writes == []


# ---------------------------------------------------------------------------
# mongodb_atlas_federation_role_mapping
# ---------------------------------------------------------------------------
MAPPING = dict(DIGEST, federation_settings_id=FED_ID, org_id=ORG_ID, external_group_name="dbas",
               role_assignments=[{"org_id": ORG_ID, "role": "ORG_MEMBER"}])


def test_role_mapping_create_update_delete(atlas):
    assert run(mongodb_atlas_federation_role_mapping, MAPPING)["changed"] is True
    assert len(atlas.role_mappings) == 1
    assert atlas.writes[-1][1] == (
        "https://cloud.mongodb.com/api/atlas/v2/federationSettings/%s/connectedOrgConfigs/%s/roleMappings"
        % (FED_ID, ORG_ID))
    assert run(mongodb_atlas_federation_role_mapping, MAPPING)["changed"] is False

    updated = dict(MAPPING, role_assignments=MAPPING["role_assignments"] + [{"group_id": GROUP_ID, "role": "GROUP_READ_ONLY"}])
    assert run(mongodb_atlas_federation_role_mapping, updated)["changed"] is True
    assert atlas.writes[-1][0] == "PUT"
    assert len(list(atlas.role_mappings.values())[0]["roleAssignments"]) == 2

    assert run(mongodb_atlas_federation_role_mapping, dict(MAPPING, state="absent"))["changed"] is True
    assert atlas.role_mappings == {}
    assert run(mongodb_atlas_federation_role_mapping, dict(MAPPING, state="absent"))["changed"] is False


# ---------------------------------------------------------------------------
# mongodb_atlas_org_invite
# ---------------------------------------------------------------------------
INVITE = dict(BEARER, org_id=ORG_ID, username="new.user@example.com", roles=["ORG_MEMBER"],
              group_role_assignments=[{"group_id": GROUP_ID, "roles": ["GROUP_READ_ONLY"]}])


def test_org_invite_create_idempotent_delete(atlas):
    assert run(mongodb_atlas_org_invite, INVITE)["changed"] is True
    invite = list(atlas.invites.values())[0]
    assert invite["groupRoleAssignments"] == [{"groupId": GROUP_ID, "groupRoles": ["GROUP_READ_ONLY"]}]
    # pending invite, matched case-insensitively
    assert run(mongodb_atlas_org_invite, dict(INVITE, username="New.User@example.com"))["changed"] is False
    assert run(mongodb_atlas_org_invite, dict(INVITE, state="absent"))["changed"] is True
    assert atlas.invites == {}
    assert run(mongodb_atlas_org_invite, dict(INVITE, state="absent"))["changed"] is False


def test_org_invite_existing_member_is_noop(atlas):
    atlas.org_users[ORG_ID] = [{"username": "new.user@example.com"}]
    assert run(mongodb_atlas_org_invite, INVITE)["changed"] is False
    assert atlas.writes == []


def test_org_invite_check_mode(atlas):
    assert run(mongodb_atlas_org_invite, dict(INVITE, **DIGEST), check_mode=True)["changed"] is True
    assert atlas.invites == {}
