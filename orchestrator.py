from config import HyCLIP_Config
from db import HyCLIP_DB
from model import HyCLIP_Model

import hydrus_api
from hydrus_api import TagAction
import os
import time

class Orchestrator():
	def __init__(self):
		self.CFG = HyCLIP_Config()
		self.MODEL = HyCLIP_Model(self.CFG.CLIP_MODEL)
		self.DB = HyCLIP_DB(self.MODEL.dims, self.CFG.VECTOR_QUANT)

		# vector_init is per-connection; remember which scopes this connection has init'd
		self.init_scopes = set()

		# hash_id -> last time hydrus said it's not deleted, so repeat searches skip the check
		self.alive_checked = {}

		self.connect_hydrus()

	# ===== Housekeeping =====
	def shutdown(self):
		self.MODEL.unload_model()
		self.DB.commit()
		self.DB.close()

	def connect_hydrus(self):
		self.HY = hydrus_api.Client(api_url=self.CFG.API_URL, access_key=self.CFG.API_KEY)

	def update_config(self, updates):
		for key, value in updates.items():
			setattr(self.CFG, key, value)
		self.CFG.save_config()
		
		# reconnects to hydrus API in case relevant config changes
		self.connect_hydrus()
		
		return self.CFG.cfg

	def heartbeat(self):
		return {
			"model": {"model": self.MODEL.model_name, "loaded": self.MODEL.model is not None},
			"hydrus": self.hydrus_status(),
			"quant": self.DB.quant_status(),
		}


	# ===== Quant =====
	def ensure_init(self, bucket_id:int|None=None):
		"""vector_init each scope's table once per connection before searching/quantizing it."""
		if bucket_id is not None and not self.DB.bucket_is_init(bucket_id):
			self.DB.init_bucket(bucket_id)

		if bucket_id not in self.init_scopes:
			self.DB.vector_init(self.DB.model_dims, bucket_id)
			self.init_scopes.add(bucket_id)

	def quantize(self, bucket_id:int|None=None) -> dict:
		status = self.DB._quant_status(bucket_id)
		if status["expected"] == 0:
			return status  # the vector extension errors on an empty quantize

		self.ensure_init(bucket_id)
		self.DB.quant_prepare(bucket_id, self.DB.quant)

		return self.DB._quant_status(bucket_id)

	def clear_quant(self, bucket_id:int|None=None) -> dict:
		self.DB.quantize_preload_cleanup(bucket_id)
		self.DB.drop_quant_table(bucket_id)
		self.init_scopes.discard(bucket_id)
		return self.DB._quant_status(bucket_id)

	def hydrus_status(self):
		"""Probe the hydrus API for the topbar dot. search_files needs the same permission the UI's thumbnails do."""
		# TODO switch to the /verify_access_key endpoint for hydrus
		if not self.CFG.API_KEY:
			return {"status": "denied", "detail": "API_KEY not configured"}
		try:
			self.HY.search_files(tags=["hyclip:status-probe"], return_file_ids=True)
		except hydrus_api.InsufficientAccess:
			return {"status": "denied", "detail": "API key rejected or lacks permissions"}
		except hydrus_api.ConnectionError:
			return {"status": "unreachable", "detail": f"cannot reach {self.CFG.API_URL}"}
		except hydrus_api.APIError as e:  # reachable + authenticated, but something else failed
			return {"status": "denied", "detail": f"hydrus error {e.response.status_code}"}
		return {"status": "ok", "detail": "connected"}


	# ===== Hydrus file actions =====
	def file_metadata(self, hash_id:int) -> dict:
		"""Tags (display tags, all services), notes and known URLs for one file."""
		meta = self.HY.get_file_metadata(file_ids=[hash_id], include_notes=True).get("metadata", [])
		if not meta:
			raise LookupError(f"hash_id not found in hydrus: {hash_id}")
		m = meta[0]
		tags = set()
		for service in (m.get("tags") or {}).values():
			tags.update((service.get("display_tags") or {}).get("0", []))
		return {
			"hash": m.get("hash"),
			"tags": sorted(tags),
			"notes": m.get("notes") or {},
			"urls": m.get("known_urls") or [],
		}

	def open_in_hydrus(self, hash_ids:list[int], page_name:str="hyclip") -> dict:
		"""Add files to the hydrus media page named `page_name` (creating a file search page if none exists) and focus it."""
		def find(page):
			if page.get("name") == page_name and page.get("is_media_page", page.get("page_type") != 10):  # 10 = page of pages
				return page
			for child in page.get("pages", []):
				hit = find(child)
				if hit:
					return hit
			return None

		page = find(self.HY.get_pages().get("pages", {}))
		created = page is None
		if created:
			# hydrus_api has no wrapper for /manage_pages/new_page; page_type 6 = file search
			page = self.HY._api_request("POST", "/manage_pages/new_page",
				json={"page_type": 6, "page_name": page_name, "focus_page": True}).json()
		self.HY.add_files_to_page(page["page_key"], file_ids=hash_ids)
		self.HY.focus_page(page["page_key"])
		return {"page": page_name, "added": len(hash_ids), "created": created}

	def file_action(self, action:str, hash_ids:list[int], tag:str|None=None, remove_from_bucket:int|None=None) -> dict:
		"""archive / delete (to hydrus trash) / defer (tag) files, then optionally drop them from a bucket."""
		if action == "archive":
			self.HY.archive_files(file_ids=hash_ids)
		elif action == "delete":
			self.HY.delete_files(file_ids=hash_ids, reason="hyclip")
			# Embedding + bucket membership move to the trash table (this drops them from every bucket)
			trashed = self.DB.trash_embeddings(hash_ids, reason="hyclip_delete")
			return {"action": action, "count": len(hash_ids), "tag": None, "trashed": len(trashed),
				"removed_from_bucket": len(trashed) if remove_from_bucket is not None else 0}
		elif action == "defer":
			tag = tag or self.CFG.DEFER_TAG
			self.HY.add_tags(
				file_ids=hash_ids,
				service_keys_to_actions_to_tags={self.CFG.TAG_SERVICE_KEY: {TagAction.ADD: [tag]}},
			)
		else:
			raise ValueError(f"unknown action: {action}")

		removed = 0
		if remove_from_bucket is not None:
			self.DB.remove_from_bucket(remove_from_bucket, hash_ids)
			removed = len(hash_ids)
		return {"action": action, "count": len(hash_ids), "tag": tag, "removed_from_bucket": removed}


	# ===== Search =====
	ALIVE_TTL = 300  # seconds a "not deleted in hydrus" check stays valid

	def search(self, embedding:list[float], num_results:int=100, bucket_id:int|None=None) -> list[tuple[int, float]]:
		"""Search a scope, dropping (and removing from hyclip) results hydrus has trashed/deleted.
		No backfill: pruned results just shrink the result list."""
		self.ensure_init(bucket_id)
		if bucket_id is None:
			results = self.DB.search_embedding(embedding, num_results)
		else:
			results = self.DB.search_embedding_bucket(embedding, bucket_id, num_results)
		gone = self.prune_deleted([hash_id for hash_id, _ in results])
		return [R for R in results if R[0] not in gone]

	def prune_deleted(self, hash_ids:list[int]) -> set[int]:
		"""Remove embeddings hydrus reports as trashed or deleted (no trash row: those are hyclip
		deletions only). Best effort: no API key / hydrus unreachable -> nothing pruned."""
		now = time.monotonic()
		todo = [X for X in hash_ids if now - self.alive_checked.get(X, -self.ALIVE_TTL) >= self.ALIVE_TTL]
		if not todo or not self.CFG.API_KEY:
			return set()
		try:
			meta = self.HY.get_file_metadata(file_ids=todo).get("metadata", [])
		except Exception as e:
			print(f"prune_deleted: hydrus check skipped ({e.__class__.__name__})")
			return set()

		gone = set()
		for M in meta:
			if M.get("is_deleted"):
				gone.add(M["file_id"])
			else:
				self.alive_checked[M["file_id"]] = now
		if gone:
			removed = self.DB.remove_embeddings(sorted(gone))
			print(f"prune_deleted: removed {len(removed)} file(s) deleted in hydrus: {removed}")
		return gone


	# ===== Image Ingest =====
	def ingest_image(self, hash_id:int, path:str):
		if self.DB.exists_hash_id(hash_id):
			return {"hash_id": hash_id, "status": "already_ingested"}
		if not self.MODEL.check_filetype(path):
			return {"hash_id": hash_id, "status": "skipped"}
		
		embedding = self.MODEL.eval_image(path)

		if embedding is None:
			return {"hash_id": hash_id, "status": "failed"}

		self.DB.insert_embedding(hash_id, embedding)
		self.DB.commit()
		self.DB.dequeue_hashes([hash_id])

		return {"hash_id": hash_id, "status": "ingested"}

	def ingest_image_batch(self, pending:list[tuple[int, str]]):
		results = []
		to_eval = []

		for k, (hash_id, path) in enumerate(pending):
			if self.DB.exists_hash_id(hash_id):
				results.append({"hash_id": hash_id, "status": "already_ingested"})
				continue
			if not self.MODEL.check_filetype(path):
				results.append({"hash_id": hash_id, "status": "skipped"})
				continue
			if not os.path.exists(path):
				results.append({"hash_id": hash_id, "status": "not_found"})
				continue
			# List of indexes of pending to evaluate
			to_eval.append(k)

		embeddings = self.MODEL.eval_image_batch([pending[k][1] for k in to_eval], self.CFG.EVAL_WORKERS)

		inserts = []
		for k, embedding in zip(to_eval, embeddings):
			hash_id = pending[k][0]
			if embedding is None:
				results.append({"hash_id": hash_id, "status": "failed"})
				continue
			results.append({"hash_id": hash_id, "status": "ingested"})
			inserts.append(hash_id)
			self.DB.insert_embedding(hash_id, embedding)

		self.DB.commit()
		self.DB.dequeue_hashes(inserts)

		return results

	# ===== Buckets =====
	def add_file_ids_to_bucket(self, bucket_id:int, hash_ids:list[int]) -> dict:
		"""Add already-ingested hash_ids to the bucket (dequeuing them); return the rest with their paths for the client to ingest.
		Ids hydrus has no local path for come back in `unknown`. Raises ValueError for an unknown bucket."""
		members = set(self.DB.get_bucket_members(bucket_id) or [])

		ingested, not_ingested = [], []
		for hid in hash_ids:
			(ingested if self.DB.exists_hash_id(hid) else not_ingested).append(hid)

		to_add = [hid for hid in ingested if hid not in members]
		if to_add:
			self.DB.add_to_bucket(bucket_id, to_add)
			self.DB.dequeue_hashes(to_add)

		pending, unknown = [], []
		for hid in not_ingested:
			try:
				path = self.HY.get_file_path(file_id=hid)["path"]
			except Exception:
				unknown.append(hid)  # unknown to hydrus, or no local file (trashed/deleted)
				continue
			pending.append({"hash_id": hid, "path": path})

		already_queued = len(self.DB.get_queued_ids([p["hash_id"] for p in pending]))

		return {"added": len(to_add), "pending": pending, "already_queued": already_queued, "unknown": unknown}


	# ===== Queue working =====
	def enqueue(self, tag:str="hyclip:ingest", max_evaluate:int|None=None, remove_tag:bool=True):
		"""Find hydrus files tagged `tag` and load them into the ingest queue. Removes the tag when remove_tag is set."""

		file_ids = self.HY.search_files(tags=[tag], return_file_ids=True).get("file_ids", [])

		found = len(file_ids)
		if max_evaluate:
			file_ids = file_ids[:max_evaluate]

		to_enqueue = []
		skipped = 0
		for fid in file_ids:
			try:
				path = self.HY.get_file_path(file_id=fid)["path"]
			except Exception:
				skipped += 1  # no local path (e.g. trashed/deleted)
				continue
			to_enqueue.append((fid, path))

		if to_enqueue:
			self.DB.enqueue_hashes(to_enqueue)
			
			if remove_tag:
				self.HY.add_tags(
					file_ids=[fid for fid, _ in to_enqueue],
					service_keys_to_actions_to_tags={self.CFG.TAG_SERVICE_KEY: {TagAction.DELETE: [tag]}},
				)

		return {"found": found, "enqueued": len(to_enqueue), "skipped": skipped}

	def work_queue_batch(self, batch_size:int|None=None):
		# TODO wrap ingest_image_batch and edit webUI for new response structure
		if batch_size is None:
			batch_size = self.CFG.INGEST_BATCH_SIZE
			
		batch = self.DB.get_next_queue(batch_size)

		ingested = exists = skipped = errors = 0
		to_eval = []
		for hash_id, path in batch:
			if not os.path.exists(path):
				errors += 1
				continue
			if self.DB.exists_hash_id(hash_id):
				exists += 1
				continue
			if not self.MODEL.check_filetype(path):
				skipped += 1
				continue
			to_eval.append((hash_id, path))

		for hash_id, embedding in zip([h for h, _ in to_eval], self.MODEL.eval_image_batch([p for _, p in to_eval], self.CFG.EVAL_WORKERS)):
			if embedding is None:
				errors += 1
				continue
			self.DB.insert_embedding(hash_id, embedding)
			ingested += 1

		self.DB.commit()
		self.DB.dequeue_hashes([fid for fid, _ in batch])

		return {"processed": len(batch), "ingested": ingested, "already_ingested": exists,
			"skipped": skipped, "errors": errors, "remaining": self.DB.get_num_queue() or 0}

	# ===== Tags =====
	def make_tag(self, tag:str, search_limit:int=1000):
		"""Compute & store the centroid embedding for files hydrus tags with `tag`.
		Reuses already-ingested embeddings (no model load needed); files not yet
		ingested are skipped. The client loops one tag per call for progress."""
		query = [f"system:limit={search_limit}", tag]
		file_ids = self.HY.search_files(tags=query, file_sort_type=4, return_file_ids=True).get("file_ids", [])
		ingested = [fid for fid in file_ids if self.DB.exists_hash_id(fid)]

		embeddings = self.DB.get_embeddings(ingested)
		centroid = self.DB.vec_centroid(embeddings)
		if centroid is None:
			raise ValueError(f'no ingested files match "{tag}"')
		self.DB.insert_tag(tag, centroid)
		self.DB.commit()
		return {"tag": tag, "matched": len(file_ids), "ingested": len(ingested)}

