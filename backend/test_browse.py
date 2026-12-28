"""Browse integration regressions with controlled upstream responses."""

import unittest
from unittest.mock import Mock, patch

import requests
from flask import Flask
from werkzeug.datastructures import MultiDict

from backend import browse, immich_api, routes
from backend.immich_api import StructuredSearchError
from backend.jobs import _drop_tag_scans
from backend.state import _asset_key_map

ALBUM = "10000000-0000-4000-8000-000000000001"
PERSON_A = "20000000-0000-4000-8000-000000000001"
PERSON_B = "20000000-0000-4000-8000-000000000002"
ASSET_A = "30000000-0000-4000-8000-000000000001"
ASSET_B = "30000000-0000-4000-8000-000000000002"
TAG_A = "40000000-0000-4000-8000-000000000001"
TAG_B = "40000000-0000-4000-8000-000000000002"
ENV = {"url": "https://immich.test", "api_keys": ["reader", "owner"], "api_key": "reader"}
OWNERS = [{"key_idx": 0, "id": "user-a"}, {"key_idx": 1, "id": "user-b"}]


def response(data, status=200):
    result = Mock(status_code=status)
    result.json.return_value = data
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError()
    return result


def asset(aid=ASSET_A, owner="user-b", size=500):
    return {"id": aid, "ownerId": owner, "type": "VIDEO", "originalFileName": "holiday.mp4",
            "exifInfo": {"fileSizeInByte": size, "codec": "h264"}}


def filters(**values):
    return {"album_id": "", "person_ids": [], "exclude_person_ids": [], "city": "", "state": "", "country": "",
            "exclude_tag": "", **values}


class SearchPaginationTest(unittest.TestCase):
    def test_cursor_is_followed_without_legacy_parameters(self):
        with patch.object(immich_api.requests, "post", side_effect=[
            response({"assets": {"items": [asset()], "nextCursor": "next"}}),
            response({"assets": {"items": [asset(ASSET_B)], "nextCursor": None}}),
        ]) as post:
            result = immich_api.search_metadata_filtered(ENV, {"albumIds": {"any": [ALBUM]}})
        self.assertEqual(len(result), 2)
        self.assertEqual(post.call_args_list[1].kwargs["json"]["cursor"], "next")
        self.assertNotIn("page", post.call_args.kwargs["json"])
        self.assertNotIn("albumIds", post.call_args.kwargs["json"])

    def test_trash_is_excluded_unless_requested(self):
        page = response({"assets": {"items": [], "nextCursor": None}})
        for asset_filter, expected in (({}, {"eq": None}), ({"trashedAt": {"ne": None}}, {"ne": None})):
            with self.subTest(asset_filter=asset_filter), patch.object(
                    immich_api.requests, "post", return_value=page) as post:
                immich_api.search_metadata_filtered(ENV, asset_filter)
            self.assertEqual(post.call_args.kwargs["json"]["filter"]["trashedAt"], expected)

    def test_assets_without_extracted_metadata_are_left_out(self):
        pending = {**asset(ASSET_B), "exifInfo": None}
        with patch.object(immich_api.requests, "post", side_effect=[
            response({"assets": {"items": [pending], "nextCursor": "next"}}),
            response({"assets": {"items": [asset()], "nextCursor": None}}),
        ]):
            result = immich_api.search_metadata_filtered(ENV, {})
        self.assertEqual([item["id"] for item in result], [ASSET_A])

    def test_partial_cursor_results_fail(self):
        bad_pages = [
            response({}), response({"assets": {"items": [], "nextCursor": "next"}}),
            response({"assets": {"items": []}}), response({}, 403),
            response({"assets": {"items": "invalid", "nextCursor": None}}),
            response({"assets": {"items": [{}], "nextCursor": None}}),
            requests.ConnectionError(),
        ]
        for bad in bad_pages:
            with self.subTest(bad=bad), patch.object(immich_api.requests, "post", side_effect=[
                response({"assets": {"items": [asset()], "nextCursor": "next"}}), bad,
            ]), self.assertRaises(StructuredSearchError):
                immich_api.search_metadata_filtered(ENV, {"type": {"eq": "VIDEO"}})

    def test_cursor_limit_is_an_error(self):
        with patch.object(immich_api.requests, "post", return_value=response({
            "assets": {"items": [asset()], "nextCursor": "next"},
        })), self.assertRaisesRegex(StructuredSearchError, "scan limit"):
            immich_api.search_metadata_filtered(ENV, {}, max_pages=1)

    def test_legacy_follows_token_and_rejects_incomplete_results(self):
        with patch.object(immich_api.requests, "post", side_effect=[
            response({"assets": {"items": [asset()], "nextPage": "3"}}),
            response({"assets": {"items": [], "nextPage": None}}),
        ]) as post:
            self.assertEqual(len(immich_api.search_metadata_all(ENV, {})), 1)
        self.assertEqual(post.call_args.kwargs["json"]["page"], 3)
        for block in ({"items": []}, {"items": [asset()], "nextPage": "1"}):
            with self.subTest(block=block), patch.object(immich_api.requests, "post", return_value=response({"assets": block})), self.assertRaises(StructuredSearchError):
                immich_api.search_metadata_all(ENV, {})
        with patch.object(immich_api.requests, "post", return_value=response({"assets": {
            "items": [asset()], "nextPage": "2",
        }})), self.assertRaisesRegex(StructuredSearchError, "scan limit"):
            immich_api.search_metadata_all(ENV, {}, max_pages=1)


class MetadataBrowseTest(unittest.TestCase):
    def setUp(self):
        browse._discovery_cache.clear()
        routes._asset_cache.clear()
        self.map_before = dict(_asset_key_map)
        self.addCleanup(lambda: (_asset_key_map.clear(), _asset_key_map.update(self.map_before)))
        owner_patch = patch.object(browse, "fetch_key_owners", return_value=OWNERS)
        owner_patch.start()
        self.addCleanup(owner_patch.stop)
        name_patch = patch.object(immich_api, "owner_name_for", return_value="Owner")
        name_patch.start()
        self.addCleanup(name_patch.stop)

    def collect(self, metadata=None, media="video", keys=None, **kwargs):
        return browse.collect_filtered(ENV, [0, 1] if keys is None else keys, media,
                                       metadata or filters(), kwargs.get("dates"), kwargs.get("min_bytes", 0),
                                       kwargs.get("user", ""), kwargs.get("search", ""), kwargs.get("codec", ""))

    def test_builder_composes_all_metadata_and_dates(self):
        metadata = browse.metadata_filters(MultiDict([
            ("album_id", ALBUM), ("person_id", PERSON_B), ("person_id", PERSON_A),
            ("person_id", PERSON_B), ("city", " Vienna "), ("state", "Vienna"), ("country", "Austria"),
        ]))
        result = browse.build_filter("motionphoto", metadata, {"start": "start", "end": "end"})
        self.assertEqual(result, {"type": {"eq": "IMAGE"}, "isMotion": {"eq": True},
                                  "albumIds": {"any": [ALBUM]}, "personIds": {"any": [PERSON_A, PERSON_B]},
                                  "city": {"eq": "Vienna"}, "state": {"eq": "Vienna"},
                                  "country": {"eq": "Austria"}, "takenAt": {"gte": "start", "lt": "end"}})
        for query in ({"album_id": "bad"}, {"person_id": ""}, {"person_id": "bad"},
                      {"exclude_person_id": ""}, {"exclude_person_id": "bad"},
                      {"person_id": PERSON_A, "exclude_person_id": PERSON_A}, {"exclude_tag": " "}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                browse.metadata_filters(MultiDict(query))

    def test_builder_includes_and_excludes_people_together(self):
        for query, expected in (
            ([("exclude_person_id", PERSON_B), ("exclude_person_id", PERSON_A), ("exclude_person_id", PERSON_B)],
             {"none": [PERSON_A, PERSON_B]}),
            ([("person_id", PERSON_A), ("exclude_person_id", PERSON_B)], {"any": [PERSON_A], "none": [PERSON_B]}),
        ):
            for media in ("video", "image", "motionphoto"):
                with self.subTest(query=query, media=media):
                    result = browse.build_filter(media, browse.metadata_filters(MultiDict(query)))
                    self.assertEqual(result["personIds"], expected)

    def test_discovery_merges_shared_albums_and_caches_by_keys_and_credentials(self):
        with patch.object(browse, "_get", return_value=[{"id": ALBUM, "albumName": "Trip", "ownerId": "user-b"}]) as get:
            albums = browse.discover(ENV, [0, 1], "albums")
            self.assertEqual(albums[0]["key_indices"], [0, 1])
            self.assertEqual(albums[0]["owner_id"], "user-b")
            browse.discover(ENV, [0, 1], "albums")
            self.assertEqual(get.call_count, 2)
            browse.discover(ENV, [1], "albums")
            browse.discover({**ENV, "api_keys": ["changed"]}, [0], "albums")
            self.assertEqual(get.call_count, 4)

    def test_people_discovery_preserves_same_name_ids_and_pages(self):
        with patch.object(browse, "_get", side_effect=[
            {"people": [{"id": PERSON_A, "name": "Alex"}], "hasNextPage": True},
            {"people": [{"id": PERSON_B, "name": "Alex"}], "hasNextPage": False},
        ]) as get:
            people = browse.discover(ENV, [1], "people", "Alex")
        self.assertEqual({p["id"] for p in people}, {PERSON_A, PERSON_B})
        self.assertEqual(get.call_args.args[2], {"page": 2, "size": 1000, "name": "Alex"})

    def test_failed_discovery_is_not_cached(self):
        with patch.object(browse, "_get", side_effect=[[{"id": ALBUM}], StructuredSearchError("failed")]), self.assertRaises(StructuredSearchError):
            browse.discover(ENV, [0, 1], "albums")
        self.assertFalse(browse._discovery_cache)

    def test_shared_results_are_unique_and_use_owner_key(self):
        with patch.object(browse, "discover", return_value=[{"id": ALBUM, "key_indices": [0, 1]}]), patch.object(
            browse, "search_metadata_filtered", return_value=[asset(), asset(ASSET_B, "foreign")]
        ) as search:
            summaries, assignments = self.collect(filters(album_id=ALBUM))
        self.assertEqual(len(summaries), 1)
        self.assertEqual(assignments, {ASSET_A: 1})
        self.assertEqual(search.call_count, 2)

    def test_unselected_owner_is_excluded_even_if_shared_asset_is_visible(self):
        with patch.object(browse, "search_metadata_filtered", return_value=[asset()]):
            self.assertEqual(self.collect(filters(city="Vienna"), keys=[0]), ([], {}))

    def test_people_ids_are_scoped_by_library_without_name_substitution(self):
        with patch.object(browse, "discover", return_value=[{"id": PERSON_A, "key_indices": [1]}]), patch.object(
            browse, "search_metadata_filtered", return_value=[asset()]
        ) as search:
            self.collect(filters(person_ids=[PERSON_A]))
        self.assertEqual(search.call_count, 1)
        self.assertEqual(search.call_args.args[0]["api_key"], "owner")
        self.assertEqual(search.call_args.args[1]["personIds"], {"any": [PERSON_A]})

    def test_stale_album_and_person_ids_fail_without_scanning(self):
        for metadata in (filters(album_id=ALBUM), filters(person_ids=[PERSON_A]),
                         filters(exclude_person_ids=[PERSON_A])):
            with self.subTest(metadata=metadata), patch.object(browse, "discover", return_value=[]), patch.object(
                browse, "search_metadata_filtered"
            ) as search, self.assertRaises(ValueError):
                self.collect(metadata)
            search.assert_not_called()

    def test_only_keys_with_album_access_participate(self):
        with patch.object(browse, "discover", return_value=[{"id": ALBUM, "key_indices": [0]}]), patch.object(
            browse, "search_metadata_filtered", return_value=[asset()]
        ) as search:
            summaries, assignments = self.collect(filters(album_id=ALBUM))
        self.assertEqual(search.call_count, 1)
        self.assertEqual(search.call_args.args[0]["api_key"], "reader")
        self.assertEqual(assignments, {ASSET_A: 1})
        self.assertEqual(len(summaries), 1)

    def test_missing_owner_identity_and_partial_key_failure_fail_the_scan(self):
        with patch.object(browse, "fetch_key_owners", return_value=[OWNERS[0], {"key_idx": 1, "id": ""}]), self.assertRaises(StructuredSearchError):
            self.collect(filters(city="Vienna"))
        before = dict(_asset_key_map)
        with patch.object(browse, "search_metadata_filtered", side_effect=[[asset()], StructuredSearchError("failed key")]), self.assertRaises(StructuredSearchError):
            self.collect(filters(city="Vienna"))
        self.assertEqual(dict(_asset_key_map), before)

    def test_owner_and_local_constraints_compose(self):
        with patch.object(browse, "search_metadata_filtered", return_value=[asset()]):
            self.assertEqual(len(self.collect(filters(city="Vienna"), min_bytes=400, search="holiday", codec="h264", user="user-b")[0]), 1)
            for kwargs in ({"min_bytes": 600}, {"search": "other"}, {"codec": "hevc"}, {"codec": "other"}, {"user": "user-a"}):
                with self.subTest(kwargs=kwargs):
                    self.assertEqual(self.collect(filters(city="Vienna"), **kwargs), ([], {}))

    def test_motion_filter_applies_to_still_and_clip_uses_owner_key(self):
        still = {**asset(), "type": "IMAGE", "livePhotoVideoId": ASSET_B}
        with patch.object(browse, "search_metadata_filtered", return_value=[still]) as search, patch.object(
            browse, "fetch_asset", return_value=asset(ASSET_B, size=600)
        ) as fetch:
            summaries, assignments = self.collect(filters(city="Vienna"), media="motionphoto", min_bytes=550)
        self.assertEqual(summaries[0]["size"], 600)
        self.assertEqual(assignments, {ASSET_A: 1})
        self.assertEqual(search.call_args.args[1]["isMotion"], {"eq": True})
        self.assertEqual(fetch.call_args.args[0]["api_key"], "owner")
        with patch.object(browse, "search_metadata_filtered", return_value=[still]), patch.object(
            browse, "fetch_asset", return_value=None
        ), self.assertRaises(StructuredSearchError):
            self.collect(filters(city="Vienna"), media="motionphoto")

    def exclude_tagged(self, libraries, metadata=None, **kwargs):
        """Run a scan against {api_key: (tags by full name, [(asset, tag ids)])}."""
        self.searches = []

        def get(env, path, params=None):
            self.assertEqual(path, "/api/tags")
            return [{"id": tag_id, "name": value.split("/")[-1], "value": value}
                    for value, tag_id in libraries[env["api_key"]][0].items()]

        def search(env, asset_filter):
            self.searches.append((env["api_key"], asset_filter))
            excluded = set(asset_filter.get("tagIds", {}).get("none", []))
            return [item for item, tags in libraries[env["api_key"]][1] if not excluded & set(tags)]

        with patch.object(browse, "_get", side_effect=get), patch.object(
                browse, "search_metadata_filtered", side_effect=search):
            summaries, assignments = self.collect(
                {**filters(exclude_tag="Recompressed"), **(metadata or {})}, **kwargs)
        self.assertEqual({summary["id"] for summary in summaries}, set(assignments))
        return assignments

    def test_every_key_leaves_out_the_tag_of_every_library(self):
        # The first key also returns the other library's assets, as with a shared album.
        tagged, untagged = asset(ASSET_A), asset(ASSET_B)
        libraries = {"reader": ({"Recompressed": TAG_B}, [(tagged, [TAG_A]), (untagged, [])]),
                     "owner": ({"Recompressed": TAG_A}, [(tagged, [TAG_A]), (untagged, [])])}
        for album_keys in ([0, 1], [0]):
            with self.subTest(album_keys=album_keys), patch.object(
                    browse, "discover", return_value=[{"id": ALBUM, "key_indices": album_keys}]):
                self.assertEqual(self.exclude_tagged(libraries, {"album_id": ALBUM}), {ASSET_B: 1})
            self.assertEqual([(key, asset_filter["tagIds"]) for key, asset_filter in self.searches],
                             [(ENV["api_keys"][idx], {"none": [TAG_A, TAG_B]}) for idx in album_keys])

    def test_a_library_without_the_tag_is_still_scanned(self):
        libraries = {"reader": ({"Media/Recompressed": TAG_B}, [(asset(ASSET_A, "user-a"), [TAG_B])]),
                     "owner": ({"Recompressed": TAG_A}, [(asset(ASSET_B), [TAG_A])])}
        self.assertEqual(self.exclude_tagged(libraries), {ASSET_A: 0})
        self.assertEqual([asset_filter["tagIds"] for _, asset_filter in self.searches], [{"none": [TAG_A]}] * 2)
        self.assertEqual(self.exclude_tagged(libraries, keys=[0]), {ASSET_A: 0})
        self.assertNotIn("tagIds", self.searches[0][1])

    def test_unreadable_tags_fail_the_scan(self):
        for tags in (StructuredSearchError("no permission"), {"message": "x"}, ["x"]):
            with self.subTest(tags=tags), patch.object(browse, "_get", side_effect=[tags]), patch.object(
                    browse, "search_metadata_filtered") as search, self.assertRaises(StructuredSearchError):
                self.collect(filters(exclude_tag="Recompressed"))
            search.assert_not_called()

    def test_live_photo_clips_are_read_in_bulk_when_only_the_tag_is_filtered(self):
        still = {**asset(), "type": "IMAGE", "livePhotoVideoId": ASSET_B}
        with patch.object(browse, "_get", return_value=[]), patch.object(
                browse, "search_metadata_filtered", side_effect=[[still], [asset(ASSET_B, size=600)]]
        ) as search, patch.object(browse, "fetch_asset") as fetch:
            summaries, _ = self.collect(filters(exclude_tag="Recompressed"), media="motionphoto", keys=[1])
        self.assertEqual(summaries[0]["size"], 600)
        self.assertEqual(search.call_args.args[1], {"type": {"eq": "VIDEO"}, "visibility": {"eq": "hidden"}})
        fetch.assert_not_called()

    def test_owner_verification_does_not_accept_shared_readability(self):
        with patch.object(immich_api, "fetch_key_owners", return_value=OWNERS), patch.object(
            immich_api, "fetch_asset", return_value=asset()
        ):
            self.assertEqual(immich_api.env_for_asset_verified(ENV, ASSET_A)["api_key"], "owner")
            with self.assertRaises(StructuredSearchError):
                immich_api.env_for_asset_verified({**ENV, "api_keys": ["reader"]}, ASSET_A)


class ExcludePeopleTest(unittest.TestCase):
    """Exclusions against a small library pair that answers like Immich: a key
    sees its own assets, or everything in an album it can open, and person ids
    match the faces on an asset no matter whose key asks."""

    ALICE_ALEX, ALICE_ROBIN = PERSON_A, "20000000-0000-4000-8000-000000000003"
    BEN_ALEX = PERSON_B
    # name: (owner, in Alice's shared album, people)
    ASSETS = {
        "alice-alex": ("user-a", True, {ALICE_ALEX}),
        "alice-both": ("user-a", True, {ALICE_ALEX, ALICE_ROBIN}),
        "alice-robin": ("user-a", True, {ALICE_ROBIN}),
        "alice-plain": ("user-a", False, set()),
        "ben-alex": ("user-b", False, {BEN_ALEX}),
        "ben-plain": ("user-b", False, set()),
    }

    def setUp(self):
        self.searches = []
        self.album_keys = [0, 1]
        for target, name, kwargs in (
            (browse, "fetch_key_owners", {"return_value": OWNERS}),
            (browse, "discover", {"side_effect": self.discover}),
            (browse, "search_metadata_filtered", {"side_effect": self.search}),
            (browse, "fetch_asset", {"side_effect": lambda env, aid: asset(aid, size=700)}),
            (immich_api, "owner_name_for", {"return_value": "Owner"}),
        ):
            mock = patch.object(target, name, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)

    def discover(self, env, key_indices, kind):
        known = ({ALBUM: self.album_keys} if kind == "albums" else
                 {self.ALICE_ALEX: [0], self.ALICE_ROBIN: [0], self.BEN_ALEX: [1]})
        return [{"id": item, "key_indices": [idx for idx in keys if idx in key_indices]}
                for item, keys in known.items() if set(keys) & set(key_indices)]

    def search(self, env, asset_filter):
        self.searches.append((env["api_key"], asset_filter))
        user = "user-a" if env["api_key"] == "reader" else "user-b"
        people = asset_filter.get("personIds", {})
        return [{**asset(name, owner), "livePhotoVideoId": "clip-" + name}
                for name, (owner, in_album, faces) in self.ASSETS.items()
                if (in_album if "albumIds" in asset_filter else owner == user)
                and ("any" not in people or faces & set(people["any"]))
                and not faces & set(people.get("none", []))]

    def names(self, keys=(0, 1), media="video", **metadata):
        summaries, assignments = browse.collect_filtered(
            ENV, list(keys), media, filters(**metadata), None, 0, "", "", "")
        self.assertEqual({item["id"] for item in summaries}, set(assignments))
        return sorted(assignments)

    def test_a_library_that_does_not_know_the_person_is_still_scanned(self):
        for media in ("video", "image", "motionphoto"):
            with self.subTest(media=media):
                self.assertEqual(self.names(media=media, exclude_person_ids=[self.ALICE_ALEX]),
                                 ["alice-plain", "alice-robin", "ben-alex", "ben-plain"])
        self.assertEqual(self.names(exclude_person_ids=[self.ALICE_ALEX, self.BEN_ALEX]),
                         ["alice-plain", "alice-robin", "ben-plain"])
        self.assertEqual(self.names(keys=[1], exclude_person_ids=[self.BEN_ALEX]), ["ben-plain"])

    def test_shared_album_does_not_bring_an_excluded_person_back(self):
        self.assertEqual(self.names(album_id=ALBUM, exclude_person_ids=[self.ALICE_ALEX]), ["alice-robin"])
        # Both keys can open the album, so both have to leave the person out.
        self.assertEqual([(key, search["personIds"]) for key, search in self.searches],
                         [("reader", {"none": [self.ALICE_ALEX]}), ("owner", {"none": [self.ALICE_ALEX]})])

    def test_exclusion_holds_when_only_the_other_key_opens_the_album(self):
        self.album_keys = [1]
        self.assertEqual(self.names(album_id=ALBUM, exclude_person_ids=[self.ALICE_ALEX]), ["alice-robin"])
        self.assertEqual([key for key, _ in self.searches], ["owner"])

    def test_include_and_exclude_different_people(self):
        self.assertEqual(self.names(person_ids=[self.ALICE_ROBIN], exclude_person_ids=[self.ALICE_ALEX]),
                         ["alice-robin"])
        # Include still skips the key that knows none of the chosen people.
        self.assertEqual([key for key, _ in self.searches], ["reader"])
        self.assertEqual(self.names(person_ids=[self.ALICE_ALEX, self.BEN_ALEX],
                                    exclude_person_ids=[self.ALICE_ROBIN]), ["alice-alex", "ben-alex"])

    def test_person_of_an_unselected_library_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "excluded person is unavailable"):
            self.names(keys=[1], exclude_person_ids=[self.ALICE_ALEX])
        self.assertEqual(self.searches, [])


class ExcludedLivePhotoClipTest(unittest.TestCase):
    """The video list holds the hidden clips of Live Photos, but people and tags are
    on the stills, which can differ from their clip in date, album and trash."""

    ALEX, ROBIN = PERSON_A, "20000000-0000-4000-8000-000000000003"
    BEN_ALEX = PERSON_B
    # still: (owner, people, in the trash)
    STILLS = {
        "alice-alex": ("user-a", {ALEX}, False),
        "alice-robin": ("user-a", {ROBIN}, False),
        "alice-trashed": ("user-a", {ALEX}, True),
        "alice-nobody": ("user-a", set(), False),
        "ben-alex": ("user-b", {BEN_ALEX}, False),
        "ben-nobody": ("user-b", set(), False),
    }
    TAGS = {"alice-robin": TAG_A, "alice-trashed": TAG_A, "ben-nobody": TAG_B}
    PEOPLE = [{"id": ALEX, "key_indices": [0]}, {"id": ROBIN, "key_indices": [0]}, {"id": BEN_ALEX, "key_indices": [1]}]

    def setUp(self):
        self.lookups = []
        for target, name, kwargs in (
            (browse, "fetch_key_owners", {"return_value": OWNERS}),
            (browse, "discover", {"side_effect": lambda env, keys, kind: self.PEOPLE if kind == "people"
                                  else [{"id": ALBUM, "key_indices": [0, 1]}]}),
            (browse, "find_tag", {"side_effect": lambda env, name: {"reader": TAG_A, "owner": TAG_B}[env["api_key"]]}),
            (browse, "search_metadata_filtered", {"side_effect": self.search}),
            (immich_api, "owner_name_for", {"return_value": "Owner"}),
        ):
            mock = patch.object(target, name, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)

    def search(self, env, asset_filter):
        user = "user-a" if env["api_key"] == "reader" else "user-b"
        if asset_filter["type"] == {"eq": "VIDEO"}:
            return [asset("video-" + user, user)] + [
                {**asset("clip-" + name, owner), "visibility": "hidden"}
                for name, (owner, _, _) in self.STILLS.items() if owner == user]
        self.lookups.append(env["api_key"])
        if "takenAt" in asset_filter or "albumIds" in asset_filter:
            return []
        in_trash = asset_filter.get("trashedAt", {"eq": None}) == {"ne": None}
        wanted = {field: set(ids["any"]) for branch in asset_filter["or"] for field, ids in branch.items()}
        return [{**asset(name, owner), "type": "IMAGE", "livePhotoVideoId": "clip-" + name}
                for name, (owner, people, trashed) in self.STILLS.items()
                if owner == user and trashed == in_trash and (
                    people & wanted.get("personIds", set()) or self.TAGS.get(name) in wanted.get("tagIds", ()))]

    def clips(self, *excluded, dates=None, min_bytes=0, user="", search="", codec="", **metadata):
        summaries, assignments = browse.collect_filtered(
            ENV, [0, 1], "video", filters(exclude_person_ids=list(excluded), **metadata),
            dates, min_bytes, user, search, codec)
        self.assertEqual({item["id"] for item in summaries}, set(assignments))
        return sorted(aid[5:] for aid in assignments if aid.startswith("clip-"))

    def test_clips_of_every_excluded_person_go_in_every_library(self):
        self.assertEqual(self.clips(self.ALEX, self.ROBIN, self.BEN_ALEX), ["alice-nobody", "ben-nobody"])
        self.assertEqual(self.clips(self.ROBIN), ["alice-alex", "alice-nobody", "alice-trashed", "ben-alex", "ben-nobody"])

    def test_a_still_in_the_trash_still_counts(self):
        self.assertNotIn("alice-trashed", self.clips(self.ALEX))

    def test_clips_of_tagged_stills_go_in_every_library(self):
        self.assertEqual(self.clips(exclude_tag="Recompressed"), ["alice-alex", "alice-nobody", "ben-alex"])

    def test_one_lookup_covers_people_and_tag(self):
        self.assertEqual(self.clips(self.BEN_ALEX, exclude_tag="Recompressed"), ["alice-alex", "alice-nobody"])
        # Once per library for stills in the timeline and once for the trash.
        self.assertEqual(self.lookups, ["reader", "reader", "owner", "owner"])

    def test_date_and_album_of_the_list_do_not_narrow_the_lookup(self):
        expected = ["alice-nobody", "alice-robin", "ben-alex", "ben-nobody"]
        self.assertEqual(self.clips(self.ALEX, dates={"start": "2026-01-01T00:00:00Z", "end": None}), expected)
        self.assertEqual(self.clips(self.ALEX, album_id=ALBUM), expected)

    def test_lookup_only_runs_for_clips_left_in_the_list(self):
        for kwargs in ({"min_bytes": 600}, {"search": "other"}, {"codec": "hevc"}, {"user": "nobody"}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.clips(self.ALEX, **kwargs), [])
                self.assertEqual(self.lookups, [])
        self.clips(self.ALEX, user="user-b")
        self.assertEqual(set(self.lookups), {"owner"})
        self.lookups.clear()
        self.assertEqual(len(self.clips(city="Vienna")), len(self.STILLS))
        self.assertEqual(self.lookups, [])


class BrowseRoutesTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(routes.bp)
        self.client = app.test_client()
        routes._asset_cache.clear()
        for name, value in (("get_env", ENV), ("fetch_users", []), ("supports_structured_search", True)):
            mock = patch.object(routes, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_invalid_filters_or_explicit_keys_are_rejected(self):
        same_person = f"person_id={PERSON_A}&exclude_person_id={PERSON_A}"
        for query in ("album_id=no", "person_id=no", "exclude_person_id=no", same_person, "keys=99", "keys=", "keys=bad", "keys=0,bad"):
            with self.subTest(query=query):
                self.assertEqual(self.client.get("/api/assets?" + query).status_code, 400)

    def test_new_filters_require_verified_structured_search(self):
        with patch.object(routes, "supports_structured_search", return_value=False), patch.object(routes, "collect_filtered") as collect:
            for query in ("city=Vienna", f"exclude_person_id={PERSON_A}"):
                with self.subTest(query=query):
                    self.assertEqual(self.client.get("/api/assets?" + query).status_code, 400)
        collect.assert_not_called()

    def test_complete_filtered_totals_are_cached_with_all_filters(self):
        summary = {"id": ASSET_A, "name": "holiday", "size": 500, "potential": 100}
        with patch.object(routes, "collect_filtered", return_value=([summary], {ASSET_A: 1})) as collect:
            first = self.client.get("/api/assets?city=Vienna&min_mb=0").get_json()
            self.client.get("/api/assets?city=Vienna&min_mb=0&page=2")
            self.assertEqual(collect.call_count, 1)
            self.client.get("/api/assets?city=Vienna&country=Austria&min_mb=0")
            self.assertEqual(collect.call_count, 2)
        self.assertEqual((first["total"], first["total_size"], first["total_potential"]), (1, 500, 100))

    def test_excluded_people_are_part_of_the_cache_key(self):
        with patch.object(routes, "collect_filtered", return_value=([], {})) as collect:
            for query in (f"person_id={PERSON_A}", f"exclude_person_id={PERSON_A}", f"exclude_person_id={PERSON_B}",
                          f"exclude_person_id={PERSON_A}&exclude_person_id={PERSON_B}"):
                self.client.get("/api/assets?" + query)
            self.assertEqual(collect.call_count, 4)
            # The order of the ids does not matter.
            self.client.get(f"/api/assets?exclude_person_id={PERSON_B}&exclude_person_id={PERSON_A}")
            self.assertEqual(collect.call_count, 4)
        self.assertEqual(collect.call_args.args[3], filters(exclude_person_ids=[PERSON_A, PERSON_B]))
    def test_tag_filter_needs_structured_search_and_its_own_fresh_cache_entry(self):
        with patch.object(routes, "supports_structured_search", return_value=False):
            result = self.client.get("/api/assets?exclude_tag=Recompressed")
            self.assertEqual(result.status_code, 400)
            self.assertIn("3.2", result.get_json()["error"])
        summary = {"id": ASSET_A, "name": "holiday", "size": 500, "potential": 100}
        with patch.object(routes, "collect_filtered", return_value=([summary], {ASSET_A: 1})) as collect:
            for query, scans in (("exclude_tag=Recompressed", 1), ("exclude_tag=%20Recompressed", 1),
                                 ("exclude_tag=Small", 2), ("city=Vienna", 3)):
                self.client.get("/api/assets?" + query)
                self.assertEqual(collect.call_count, scans, query)
            self.assertEqual(collect.call_args_list[0].args[3]["exclude_tag"], "Recompressed")
            _drop_tag_scans()
            self.client.get("/api/assets?city=Vienna")
            self.assertEqual(collect.call_count, 3)
            self.client.get("/api/assets?exclude_tag=Recompressed")
            self.assertEqual(collect.call_count, 4)

    def test_failed_scan_is_not_cached_or_published_as_success(self):
        for error, status in ((StructuredSearchError("scan failed"), 502), (ValueError("stale filter"), 400)):
            with self.subTest(error=error), patch.object(routes, "collect_filtered", side_effect=error):
                result = self.client.get("/api/assets?city=Vienna")
                self.assertEqual(result.status_code, status)
                self.assertNotIn("assets", result.get_json())
                self.assertFalse(routes._asset_cache)


def photo(n, name="p.jpg", mb=1, width=None, height=None):
    exif = {"fileSizeInByte": int(mb * 1024 ** 2)}
    if width:
        exif.update(exifImageWidth=width, exifImageHeight=height)
    return {"id": f"40000000-0000-4000-8000-{n:012d}", "ownerId": "user-a", "type": "IMAGE",
            "originalFileName": name, "exifInfo": exif}


class PhotoRangeFilterTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(routes.bp)
        self.client = app.test_client()
        routes._asset_cache.clear()
        one_key = {"url": "https://immich.test", "api_keys": ["owner"], "api_key": "owner"}
        for target, name, value in ((routes, "get_env", one_key), (routes, "fetch_users", []),
                                    (immich_api, "owner_name_for", "Owner")):
            mock = patch.object(target, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def names(self, query, assets):
        with patch.object(routes, "search_metadata_all", return_value=assets):
            body = self.client.get("/api/assets?media=image&" + query).get_json()
        return sorted(a["name"] for a in body["assets"]), body

    def test_max_mb_excludes_larger(self):
        assets = [photo(1, "one.jpg", 1), photo(2, "five.jpg", 5), photo(3, "twenty.jpg", 20)]
        self.assertEqual(self.names("min_mb=2&max_mb=10", assets)[0], ["five.jpg"])

    def test_megapixel_range(self):
        assets = [photo(1, "big.jpg", width=4000, height=3000),
                  photo(2, "small.jpg", width=2000, height=1500), photo(3, "none.jpg")]
        self.assertEqual(self.names("min_mp=5", assets)[0], ["big.jpg"])
        self.assertEqual(self.names("max_mp=5", assets)[0], ["small.jpg"])
        summary = self.names("", assets)[1]["assets"]
        self.assertEqual({a["name"]: a["megapixels"] for a in summary},
                         {"big.jpg": 12.0, "small.jpg": 3.0, "none.jpg": None})

    def test_megapixel_bounds_use_the_exact_value(self):
        assets = [photo(1, "phone.jpg", width=4032, height=3024)]  # 12.192768 MP
        self.assertEqual(self.names("min_mp=12.2", assets)[0], [])
        self.assertEqual(self.names("max_mp=12.1", assets)[0], [])
        self.assertEqual(self.names("min_mp=12.19&max_mp=12.2", assets)[0], ["phone.jpg"])

    def test_format_filter_and_facets(self):
        assets = [photo(1, "a.tif"), photo(2, "b.TIFF"), photo(3, "c.dng"), photo(4, "d.jpeg"), photo(5, "e.jpg")]
        names, body = self.names("", assets)
        self.assertEqual(body["formats"], {"TIF": 1, "TIFF": 1, "DNG": 1, "JPG": 2})
        names, body = self.names("format=DNG&format=TIF", assets)
        self.assertEqual(names, ["a.tif", "c.dng"])
        self.assertEqual(body["formats"], {"TIF": 1, "TIFF": 1, "DNG": 1, "JPG": 2})
        self.assertEqual(body["total"], 2)

    def test_range_validation(self):
        for query in ("min_mb=10&max_mb=5", "max_mp=abc", "min_mp=6&max_mp=5", "max_mb=-1"):
            with self.subTest(query=query), patch.object(routes, "search_metadata_all", return_value=[]):
                result = self.client.get("/api/assets?media=image&" + query)
                self.assertEqual(result.status_code, 400)
                self.assertIn("error", result.get_json())

    def test_filter_changes_reuse_the_scan_until_refresh(self):
        assets = [photo(1, "a.tif"), photo(2, "b.jpg")]
        clock = [1000.0]
        with patch.object(routes.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(routes, "search_metadata_all", return_value=assets) as search:
            first = self.client.get("/api/assets?media=image&format=TIF").get_json()
            self.assertTrue(first["scanned_at"])
            for query in ("format=JPG", "sort=name&page=2", "search=a", "per_page=25"):
                clock[0] += 5 * 3600
                self.assertEqual(self.client.get("/api/assets?media=image&" + query).get_json()["scanned_at"],
                                 first["scanned_at"])
            self.assertEqual(search.call_count, 1)
            self.client.get("/api/assets?media=image&format=JPG&refresh=1")
            self.assertEqual(search.call_count, 2)
            self.client.get("/api/assets?media=image")
            self.assertEqual(search.call_count, 2, "the refreshed scan is stored")

    def test_ninth_scan_evicts_the_least_recently_used(self):
        with patch.object(routes, "search_metadata_all", return_value=[photo(1)]) as search:
            for mb in range(8):
                self.client.get(f"/api/assets?media=image&min_mb={mb}")
            self.client.get("/api/assets?media=image&min_mb=0")  # most recently used now
            self.client.get("/api/assets?media=image&min_mb=8")  # ninth scan evicts min_mb=1
            self.assertEqual(search.call_count, 9)
            self.client.get("/api/assets?media=image&min_mb=0")
            self.assertEqual(search.call_count, 9)
            self.client.get("/api/assets?media=image&min_mb=1")
            self.assertEqual(search.call_count, 10)

    def test_cached_rows_show_live_job_status(self):
        asset = photo(1)
        with patch.object(routes, "search_metadata_all", return_value=[asset]):
            self.assertEqual(self.names("", [asset])[1]["assets"][0]["status"], "idle")
            immich_api._jobs[asset["id"]] = {"status": "queued"}
            self.addCleanup(immich_api._jobs.pop, asset["id"], None)
            self.assertEqual(self.names("", [asset])[1]["assets"][0]["status"], "queued")
            immich_api._jobs.pop(asset["id"])
            self.assertEqual(self.names("", [asset])[1]["assets"][0]["status"], "idle")

    def test_photo_format_of_folds_jpeg_names(self):
        for name, expected in (("x.JPEG", "JPG"), ("x.jpe", "JPG"), ("x.jfif", "JPG"),
                               ("x.heic", "HEIC"), ("noext", "")):
            self.assertEqual(immich_api.photo_format_of(name), expected)


class UnfilteredScanTest(unittest.TestCase):
    """The default lists on both search generations, down to the request bodies."""

    TRASH = {"trashedAt": {"eq": None}}
    MOTION_CLIP = {**asset(ASSET_B, size=700), "type": "VIDEO"}

    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(routes.bp)
        self.client = app.test_client()
        map_before = dict(_asset_key_map)
        self.addCleanup(lambda: (_asset_key_map.clear(), _asset_key_map.update(map_before)))
        env = {**ENV, "api_keys": ["owner"], "api_key": "owner"}
        self.bodies = []
        for target, name, kwargs in (
            (routes, "get_env", {"return_value": env}),
            (routes, "fetch_users", {"return_value": []}),
            (immich_api, "owner_name_for", {"return_value": "Owner"}),
            (immich_api, "fetch_asset", {"return_value": self.MOTION_CLIP}),
            (immich_api.requests, "get", {"side_effect": self.version_response}),
            (immich_api.requests, "post", {"side_effect": self.search}),
        ):
            mock = patch.object(target, name, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)

    def version_response(self, url, **kwargs):
        self.assertTrue(url.endswith("/api/server/version"))
        if self.version is None:
            raise requests.ConnectionError()
        major, minor, patch_level = self.version
        return response({"major": major, "minor": minor, "patch": patch_level})

    def search(self, url, json, **kwargs):
        self.bodies.append(json)
        if "hidden" in str(json):
            item = self.MOTION_CLIP
        elif "isMotion" in str(json):
            item = {**asset(), "type": "IMAGE", "livePhotoVideoId": ASSET_B}
        else:
            item = asset()
        token = "nextCursor" if "filter" in json else "nextPage"
        return response({"assets": {"items": [item], token: None}})

    def scan(self, version, query):
        routes._asset_cache.clear()
        self.version, self.bodies = version, []
        result = self.client.get("/api/assets?min_mb=0&" + query)
        self.assertEqual(result.status_code, 200)
        self.assertEqual([item["id"] for item in result.get_json()["assets"]], [ASSET_A])
        return self.bodies

    def test_structured_search_from_3_2_on(self):
        video, image = {"type": {"eq": "VIDEO"}}, {"type": {"eq": "IMAGE"}}
        expected = {
            "video": [video],
            "image": [image],
            "motionphoto": [{**video, "visibility": {"eq": "hidden"}}, {**image, "isMotion": {"eq": True}}],
        }
        for version in ((3, 2, 0), (3, 4, 3), (4, 0, 1)):
            for media, asset_filters in expected.items():
                with self.subTest(version=version, media=media):
                    self.assertEqual(self.scan(version, f"media={media}&user=user-b"), [
                        {"filter": {**self.TRASH, **asset_filter}, "withExif": True, "size": 1000}
                        for asset_filter in asset_filters])

    def test_page_based_search_before_3_2(self):
        common = {"withExif": True, "page": 1, "size": 1000}
        expected = {
            "video": [{"type": "VIDEO"}],
            "image": [{"type": "IMAGE"}],
            "motionphoto": [{"type": "VIDEO", "visibility": "hidden"}, {"type": "IMAGE", "isMotion": True}],
        }
        # An unknown version must not break the list: 3.x and 4.x both accept this form.
        for version in ((3, 0, 0), (3, 1, 0), None):
            for media, bodies in expected.items():
                with self.subTest(version=version, media=media):
                    self.assertEqual(self.scan(version, f"media={media}&user=user-b"),
                                     [{**common, **body} for body in bodies])

    def test_capture_dates_on_live_photos_skip_the_clip_scan(self):
        dates = "&date_from=2024-01-01&date_to=2024-01-01&timezone=UTC"
        self.assertEqual(self.scan((4, 0, 1), "media=motionphoto" + dates), [{
            "filter": {**self.TRASH, "type": {"eq": "IMAGE"}, "isMotion": {"eq": True},
                       "takenAt": {"gte": "2024-01-01T00:00:00Z", "lt": "2024-01-02T00:00:00Z"}},
            "withExif": True, "size": 1000}])
        self.assertEqual(self.scan((3, 1, 0), "media=motionphoto" + dates), [{
            "type": "IMAGE", "isMotion": True, "withExif": True, "page": 1, "size": 1000,
            "takenAfter": "2024-01-01T00:00:00Z", "takenBefore": "2024-01-01T23:59:59.999999Z"}])


if __name__ == "__main__":
    unittest.main()
