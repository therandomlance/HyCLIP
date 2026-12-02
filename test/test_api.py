import sys
import tempfile
import shutil
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

import api
from db import HyCLIP_DB
from config import HyCLIP_Config
from model import HyCLIP_Model

TEST_DIR = Path(__file__).resolve().parent
IMG_DIR = TEST_DIR / "test_images"
DB_PATH = TEST_DIR / "test.db"


def get_images(n: int) -> list[Path]:
	imgs = sorted(f for f in IMG_DIR.iterdir() if f.suffix.lower() in (".jpg", ".png", ".jpeg"))
	assert len(imgs) >= n, f"need at least {n} images, found {len(imgs)}"
	return imgs[:n]


def main():
	# Isolate from the real db/config/model so the test never touches them.
	# The orchestrator's three objects are swapped so both the api.py endpoints
	# and the orchestrator methods (which read ORCH.DB/MODEL/CFG at call time)
	# see the test instances.
	if DB_PATH.exists():
		DB_PATH.unlink()
	real_db = api.ORCH.DB

	real_config = api.ORCH.CFG
	api.ORCH.CFG = HyCLIP_Config()
	api.ORCH.CFG.config_path = Path(tempfile.mkdtemp(prefix="hyclip_test_config")) / "config.json"
	# Force the hydrus proxy offline so the test never reaches a real hydrus,
	# regardless of what the user's actual config.json contains.
	for key in ("API_KEY", "TAG_SERVICE_KEY", "RATING_SERVICE_KEY"):
		setattr(api.ORCH.CFG, key, None)
		api.ORCH.CFG.cfg[key] = None

	real_model = api.ORCH.MODEL
	api.ORCH.MODEL = HyCLIP_Model(api.ORCH.CFG.CLIP_MODEL, verbose=False)
	EMB_DIM = api.ORCH.MODEL.dims  # follow the configured model, not a hardcoded dim
	api.ORCH.DB = HyCLIP_DB(EMB_DIM, api.ORCH.CFG.VECTOR_QUANT, str(DB_PATH), verbose=False)
	api.ORCH.init_scopes.clear()  # init tracking is per-connection; this is a new one

	client = TestClient(api.app)

	# ---- root ----
	r = client.get("/")
	assert r.status_code == 200 and r.json() == {"Hello": "World"}

	# ---- 409: model not loaded (every model-dependent endpoint) ----
	assert client.get("/model_status").json()["loaded"] is False
	for url, payload in [
		("/eval_text", {"text": "a cat"}),
		("/eval_image", {"path": str(get_images(1)[0])}),
		("/ingest_image", {"hash_id": 1, "path": str(get_images(1)[0])}),
		("/ingest_image_batch", {"items": []}),
		("/work_queue", {}),
	]:
		assert client.post(url, json=payload).status_code == 409, f"{url} should 409 with no model loaded"
	# router endpoint: eval_image_upload with no known hash_id needs the model
	assert client.post("/eval_image_upload").status_code == 409, "eval_image_upload should 409 with no model loaded"

	# ---- hydrus proxy: no API_KEY / TAG_SERVICE_KEY configured -> 503/early-return ----
	assert client.get("/hydrus_status").json()["status"] == "denied", "hydrus_status should be denied without API_KEY"
	for url in ["/thumbnail", "/file", "/file_path"]:
		assert client.get(url, params={"hash_id": 1}).status_code == 503, f"{url} should 503 without API_KEY"
	assert client.get("/resolve_hash", params={"hash": "deadbeef"}).status_code == 503, "resolve_hash should 503 without API_KEY"
	assert client.post("/ingest_enqueue", json={"tag": "hyclip:ingest"}).status_code == 503, "ingest_enqueue should 503 without TAG_SERVICE_KEY"
	assert client.get("/file_metadata", params={"hash_id": 1}).status_code == 503, "file_metadata should 503 without API_KEY"
	for url in ["/open_in_hydrus", "/archive_files", "/delete_files", "/defer_files"]:
		assert client.post(url, json={"hash_ids": [1]}).status_code == 503, f"{url} should 503 without API_KEY"

	# add_hashes_to_bucket: empty hash list short-circuits before reaching hydrus
	r = client.post("/add_hashes_to_bucket", json={"bucket_id": 1, "hashes": []})
	assert r.status_code == 200 and r.json() == {"added": 0, "pending": [], "already_queued": 0, "unknown": []}
	# non-empty hash list requires hydrus -> 503
	assert client.post("/add_hashes_to_bucket", json={"bucket_id": 1, "hashes": ["deadbeef"]}).status_code == 503
	# file_ids: empty short-circuits, non-empty also requires hydrus
	r = client.post("/add_hashes_to_bucket", json={"bucket_id": 1, "file_ids": []})
	assert r.status_code == 200 and r.json()["added"] == 0
	assert client.post("/add_hashes_to_bucket", json={"bucket_id": 1, "file_ids": [1]}).status_code == 503

	# ---- heartbeat: aggregates model + hydrus + db status ----
	hb = client.get("/heartbeat").json()
	assert {"model", "hydrus", "quant"} <= set(hb), "heartbeat missing keys"
	assert hb["model"]["loaded"] is False
	assert hb["hydrus"]["status"] == "denied"

	# ---- model: load ----
	r = client.post("/load_model")
	assert r.status_code == 200 and r.json()["loaded"] is True
	assert client.get("/model_status").json()["loaded"] is True

	# ---- eval ----
	text_emb = client.post("/eval_text", json={"text": "a photo of a cat"}).json()
	assert len(text_emb) == EMB_DIM, "text embedding dim mismatch"

	images = get_images(4)
	img_emb = client.post("/eval_image", json={"path": str(images[0])}).json()
	assert len(img_emb) == EMB_DIM, "image embedding dim mismatch"
	assert img_emb != text_emb, "text and image embeddings should differ"

	# ---- ingest ----
	r = client.post("/ingest_image", json={"hash_id": 1, "path": str(images[0])})
	assert r.status_code == 200 and r.json() == {"hash_id": 1, "status": "ingested"}
	r = client.post("/ingest_image", json={"hash_id": 1, "path": str(images[0])})
	assert r.json()["status"] == "already_ingested", "re-ingest should be idempotent"

	r = client.post("/ingest_image", json={"hash_id": 2, "path": "/does/not/exist.jpg"})
	assert r.status_code == 404, "missing file should 404"

	# wrong filetype (.gif is an image but not in the allowed set) -> skipped, not inserted
	gif_path = TEST_DIR / "skip_test.gif"
	shutil.copy(images[0], gif_path)
	try:
		r = client.post("/ingest_image", json={"hash_id": 3, "path": str(gif_path)})
		assert r.status_code == 200 and r.json()["status"] == "skipped", "wrong filetype should be skipped"
		assert not api.ORCH.DB.exists_hash_id(3), "skipped image should not be inserted"
	finally:
		gif_path.unlink()

	# batch: 3 new images (hash_ids 10-12)
	items = [{"hash_id": 10 + i, "path": str(images[i + 1])} for i in range(3)]
	r = client.post("/ingest_image_batch", json={"items": items})
	assert r.status_code == 200
	assert all(item["status"] == "ingested" for item in r.json()), r.json()
	assert api.ORCH.DB.get_num_embeddings() == 4, "expected 4 embeddings after ingest"

	# ingesting removes the file from the persistent queue
	api.ORCH.DB.enqueue_hashes([(99, str(images[0]))])
	assert api.ORCH.DB.get_num_queue() == 1
	r = client.post("/ingest_image_batch", json={"items": [{"hash_id": 99, "path": str(images[0])}]})
	assert r.json()[0]["status"] == "ingested"
	assert api.ORCH.DB.get_num_queue() == 0, "ingested file should be dequeued"

	# ---- ingest queue: queue_status + work_queue ----
	assert client.get("/queue_status").json()["queued"] == 0
	# 100 is new (gets ingested); 1 is already ingested (counted as exists).
	# Distinct paths: the queue table enforces path UNIQUE.
	api.ORCH.DB.enqueue_hashes([(100, str(images[0])), (1, str(images[1]))])
	assert client.get("/queue_status").json()["queued"] == 2
	r = client.post("/work_queue", json={"batch_size": 10})
	body = r.json()
	assert body["processed"] == 2, "work_queue should process the whole batch"
	assert body["ingested"] == 1 and body["already_ingested"] == 1, "work_queue counts wrong"
	assert body["remaining"] == 0, "queue should be empty after work_queue"
	assert client.get("/queue_status").json()["queued"] == 0

	# ---- buckets ----
	r = client.post("/create_bucket", json={"bucket_name": "test-bucket"})
	assert r.status_code == 200
	bucket_id = r.json()["bucket_id"]
	assert isinstance(bucket_id, int)

	r = client.post("/insert_into_bucket", json={"bucket_id": bucket_id, "hash_ids": [1, 10, 11]})
	assert r.status_code == 200 and r.json()["inserted"] == 3

	# un-ingested hash_ids are skipped and reported, not an error
	r = client.post("/insert_into_bucket", json={"bucket_id": bucket_id, "hash_ids": [99999]})
	assert r.status_code == 200 and r.json()["inserted"] == 0 and r.json()["unknown"] == [99999]

	buckets = client.get("/list_buckets").json()
	assert any(bucket_id == row[0] for row in buckets), buckets

	members = client.get("/list_bucket_members", params={"bucket_id": bucket_id}).json()
	assert set(members) == {1, 10, 11}, members

	# ---- search ----
	r = client.post("/search", json={"embedding": text_emb, "num_results": 2})
	assert r.status_code == 200
	hits = r.json()
	assert isinstance(hits, list) and len(hits) >= 1, f"global search returned nothing: {hits}"

	r = client.post("/search_bucket", json={"embedding": text_emb, "bucket_id": bucket_id, "num_results": 5})
	assert r.status_code == 200
	bucket_hits = [h for h, _ in r.json()]
	assert bucket_hits, "bucket search returned nothing"
	assert set(bucket_hits) <= {1, 10, 11}, f"bucket search leaked: {bucket_hits}"

	r = client.post("/search_id", json={"hash_id": 1, "num_results": 2})
	assert r.status_code == 200
	assert isinstance(r.json(), list) and len(r.json()) >= 1, "search_id returned nothing"

	r = client.post("/search_id_bucket", json={"hash_id": 1, "bucket_id": bucket_id, "num_results": 5})
	assert r.status_code == 200
	assert set(h for h, _ in r.json()) <= {1, 10, 11}, "search_id_bucket leaked"

	assert client.post("/search_id", json={"hash_id": 99999}).status_code == 404

	# ---- hydrus-deleted pruning + Delete -> trash, against a fake hydrus ----
	class FakeHydrus:
		deleted = {500}
		calls = []
		def get_file_metadata(self, file_ids, **_):
			return {"metadata": [{"file_id": X, "is_deleted": X in self.deleted} for X in file_ids]}
		def delete_files(self, file_ids, **_):
			self.calls.append(("delete", list(file_ids)))
	real_hy = api.ORCH.HY
	api.ORCH.HY = FakeHydrus()
	api.ORCH.CFG.API_KEY = "fake"  # unlocks _assert_hydrus + pruning; never reaches a real hydrus
	try:
		for X in (500, 501):
			api.ORCH.DB.insert_embedding(X, text_emb)
		api.ORCH.DB.commit()
		api.ORCH.alive_checked.clear()

		r = client.post("/search", json={"embedding": text_emb, "num_results": 50})
		ids = [h for h, _ in r.json()]
		assert r.status_code == 200 and 500 not in ids and 501 in ids, f"deleted file should be pruned from results: {ids}"
		assert not api.ORCH.DB.exists_hash_id(500), "hydrus-deleted file should leave embeddings"
		assert not api.ORCH.DB.exists_trash(500), "search-time pruning must not add trash rows"

		r = client.post("/delete_files", json={"hash_ids": [501]})
		assert r.status_code == 200 and r.json()["trashed"] == 1, r.json()
		assert FakeHydrus.calls == [("delete", [501])], "delete_files should hit hydrus"
		assert not api.ORCH.DB.exists_hash_id(501) and api.ORCH.DB.exists_trash(501), "Delete should move to trash"
	finally:
		api.ORCH.HY = real_hy
		api.ORCH.CFG.API_KEY = None
		api.ORCH.alive_checked.clear()

	# ---- quant: status, manual quantize, clear; search never auto-quantizes ----
	qs = client.get("/quant_status").json()
	assert isinstance(qs, list) and qs[0]["name"] == "global", "quant_status should list global first"
	assert {"bucket_id", "quantized", "count", "expected", "stale"} <= set(qs[0]), "quant_status shape"
	assert qs[0]["bucket_id"] is None and qs[0]["quantized"] is False, "searches above must not quantize"
	r = client.post("/quantize", json={})
	assert r.status_code == 200 and r.json()["quantized"] is True, "manual global quantize failed"
	assert client.get("/quant_status").json()[0]["quantized"] is True
	r = client.post("/quantize", json={"bucket_id": bucket_id})
	assert r.status_code == 200 and r.json()["bucket_id"] == bucket_id
	r = client.post("/clear_quant", json={})
	assert r.status_code == 200 and r.json()["quantized"] is False, "clear_quant should drop the table"
	assert client.post("/quantize", json={"bucket_id": 99999}).status_code == 404

	# ---- tags ----
	# /list_tags on an empty tags table -> [] (db.get_tags wraps the polymorphic qe None)
	assert client.get("/list_tags").json() == [], "list_tags should be [] when empty"
	# /get_tag_embedding for a missing tag -> 404 (db._assert_tag raises ValueError)
	assert client.get("/get_tag_embedding", params={"tag": "nope"}).status_code == 404, "missing tag should 404"

	# insert a tag centroid directly; the full /make_tag flow needs a live hydrus,
	# which the test forces offline (see the /ingest_enqueue 503 assertion above)
	cent = api.ORCH.DB.get_embedding(1)
	api.ORCH.DB.insert_tag("species:lopunny", cent)
	api.ORCH.DB.commit()

	tags = client.get("/list_tags").json()
	assert tags == ["species:lopunny"], f"list_tags wrong: {tags}"
	tag_vec = client.get("/get_tag_embedding", params={"tag": "species:lopunny"}).json()
	assert isinstance(tag_vec, list) and len(tag_vec) == EMB_DIM, "tag embedding dim mismatch"
	# /make_tag needs hydrus -> 503 without API_KEY (same gate as /ingest_enqueue)
	assert client.post("/make_tag", json={"tag": "species:lopunny", "search_limit": 10}).status_code == 503, "make_tag should 503 without API_KEY"

	# ---- delete ----
	r = client.post("/delete_hash", params={"hash_id": 12})
	assert r.status_code == 200 and r.json()["deleted"] is True
	assert not api.ORCH.DB.exists_hash_id(12), "hash should be gone after delete"

	# deleting a missing id should 404, not 500
	r = client.post("/delete_hash", params={"hash_id": 12})
	assert r.status_code == 404, "delete of missing hash should 404"

	r = client.post("/delete_bucket", params={"bucket_id": bucket_id})
	assert r.status_code == 200 and r.json()["deleted"] is True
	assert not api.ORCH.DB.exists_bucket(bucket_id), "bucket should be gone after delete"

	# ---- status / counts ----
	assert isinstance(client.get("/num_embeddings").json(), int)
	assert isinstance(client.get("/quant_status").json(), list)

	# get_embedding for a missing id should 404
	assert client.get("/get_embedding", params={"hash_id": 99999}).status_code == 404

	# ---- config ----
	cfg = client.get("/get_config").json()
	assert "CLIP_MODEL" in cfg and "SEARCH_LIMIT" in cfg, "config keys missing"

	r = client.post("/update_config", json={"updates": {"SEARCH_LIMIT": 5}})
	assert r.status_code == 200 and r.json()["SEARCH_LIMIT"] == 5
	assert (api.ORCH.CFG.config_path).exists(), "update_config should persist to disk"

	r = client.post("/update_config", json={"updates": {"NOT_A_KEY": 1}})
	assert r.status_code == 400, "unknown config key should 400"

	# ---- unload ----
	r = client.post("/unload_model")
	assert r.status_code == 200 and r.json()["loaded"] is False
	# after unload, model-dependent endpoints 409 again
	assert client.post("/eval_text", json={"text": "a cat"}).status_code == 409, "eval_text should 409 after unload"

	api.ORCH.CFG = real_config
	api.ORCH.DB.DB.close()
	api.ORCH.DB = real_db
	api.ORCH.MODEL = real_model
	print("ALL TESTS PASSED")


if __name__ == "__main__":
	main()
