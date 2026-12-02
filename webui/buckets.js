"use strict";

async function refreshBuckets() {
	const buckets = await api("/list_buckets");

	const sel = $("#bucket-select");
	const prev = sel.value;
	sel.replaceChildren();
	for (const [id, name] of buckets) sel.append(new Option(name, id));
	sel.value = prev;

	const list = $("#bucket-list");
	list.replaceChildren();
	for (const [id, name] of buckets) {
		const row = document.createElement("div");
		row.className = "term-row";
		const label = document.createElement("span");
		label.className = "ref-label";
		label.textContent = name;
		try {
			const members = await api(`/list_bucket_members?bucket_id=${id}`);
			label.textContent = `${name} (${members.length})`;
		} catch {
			label.textContent = `${name} (?)`;
		}
		const ren = document.createElement("button");
		ren.className = "btn remove-btn"; ren.textContent = "✎"; ren.title = "Rename bucket";
		ren.onclick = () => {
			const input = document.createElement("input");
			input.type = "text";
			input.value = name;
			label.replaceWith(input);
			input.focus();
			input.select();
			let done = false;
			const finish = async (save) => {
				if (done) return;
				done = true;
				const newName = input.value.trim();
				if (save && newName && newName !== name) {
					try { await post("/rename_bucket", { bucket_id: id, bucket_name: newName }); }
					catch (e) { status(`Error: ${e.message}`); }
				}
				refreshBuckets();
			};
			input.onkeydown = (e) => {
				if (e.key === "Enter") finish(true);
				else if (e.key === "Escape") finish(false);
			};
			input.onblur = () => finish(true);
		};
		const del = document.createElement("button");
		del.className = "btn remove-btn"; del.textContent = "✕"; del.title = "Delete bucket";
	del.onclick = async () => {
		if (!confirm(`Delete bucket "${name}"?`)) return;
		try {
			await api(`/delete_bucket?bucket_id=${id}`, { method: "POST" });
			refreshBuckets();
		} catch (e) { status(`Error deleting bucket: ${e.message}`); }
	};
		row.append(label, ren, del);
		list.append(row);
	}
}

$("#create-bucket").onclick = async () => {
	const name = $("#bucket-name-input").value.trim();
	if (!name) return;
	try {
		await post("/create_bucket", { bucket_name: name });
		$("#bucket-name-input").value = "";
		refreshBuckets();
	} catch (e) { status(`Error: ${e.message}`); }
};

const ID_MODE_PLACEHOLDER = {
	hash: "One hydrus sha256 hash per line",
	file_id: "One hydrus file_id per line",
};
const idMode = $("#id-mode");
idMode.value = localStorage.getItem("hyclip.bucketIdMode") ?? "hash";
const applyIdMode = () => {
	localStorage.setItem("hyclip.bucketIdMode", idMode.value);
	$("#hash-input").placeholder = ID_MODE_PLACEHOLDER[idMode.value];
};
idMode.onchange = applyIdMode;
applyIdMode();

$("#add-hashes").onclick = async () => {
	const bucketId = $("#bucket-select").value;
	if (!bucketId) { status("Create a bucket first"); return; }
	const lines = $("#hash-input").value.split("\n").map((h) => h.trim()).filter(Boolean);
	if (!lines.length) return;
	const byId = idMode.value === "file_id";
	let body;
	if (byId) {
		const bad = lines.filter((l) => !/^\d+$/.test(l));
		if (bad.length) { status(`Not a file_id: ${bad.slice(0, 3).join(", ")}${bad.length > 3 ? "…" : ""}`); return; }
		body = { bucket_id: Number(bucketId), file_ids: lines.map(Number) };
	} else {
		body = { bucket_id: Number(bucketId), hashes: lines };
	}

	$("#add-hashes").dataset.busy = "1";
	updateRequires();
	const bar = $("#add-progress");
	const counts = $("#add-counts");
	const step = $("#add-step");
	bar.hidden = true;
	counts.textContent = "";
	step.textContent = byId ? "Step 1: Adding ingested files…" : "Step 1: Resolving hashes…";
	status(byId ? `Adding ${lines.length} file_id(s)…` : `Resolving ${lines.length} hash(es)…`);
	try {
		const r = await post("/add_hashes_to_bucket", body);

		// Ingest the pending files in batches, adding each newly-ingested batch to the bucket
		const pending = r.pending;
		const BATCH = 20;
		let ingested = 0, skipped = 0, already = 0, errors = 0;
		if (pending.length) {
			step.textContent = "Step 2: Ingesting new images…";
			const ms = await api("/model_status");
			if (!ms.loaded) {
				status("Loading model…");
				await api("/load_model", { method: "POST" });
				refreshModelStatus();
			}
			bar.hidden = false;
			bar.max = pending.length;
			bar.value = 0;
		}
		for (let i = 0; i < pending.length; i += BATCH) {
			const chunk = pending.slice(i, i + BATCH);
			status(`Ingesting ${Math.min(i + BATCH, pending.length)}/${pending.length}…`);
			try {
				const results = await post("/ingest_image_batch", { items: chunk });
				const newIds = [];
				for (const res of results) {
					if (res.status === "ingested") newIds.push(res.hash_id);
					else if (res.status === "already_ingested") already++;
					else if (res.status === "skipped") skipped++;
					else if (res.status === "failed") errors++;
				}
				if (newIds.length) {
					await post("/insert_into_bucket", { bucket_id: Number(bucketId), hash_ids: newIds });
					ingested += newIds.length;
				}
			} catch (e) {
				// A 404 (or other batch failure) aborts just this chunk; keep going so one
				// missing file can't kill the whole run.
				errors += chunk.length;
				status(`Chunk ${i / BATCH + 1} failed: ${e.message}`);
			}
			bar.value = Math.min(i + BATCH, pending.length);
			counts.textContent = `${bar.value}/${pending.length} | ingested: ${ingested}  skipped: ${skipped}  already: ${already}  errors: ${errors}`;
		}

		const out = $("#add-result");
		out.replaceChildren();
		const summary = document.createElement("p");
		summary.textContent = `Added ${r.added + ingested + already} to bucket (${r.added + already} already ingested, ${ingested} newly ingested), ` +
			`${skipped} skipped, ${errors} failed, ${r.already_queued} already in queue, ${r.unknown.length} unknown.`;
		out.append(summary);
		if (r.unknown.length) {
			const pre = document.createElement("pre");
			pre.textContent = r.unknown.join("\n");
			out.append(pre);
		}
		status("Done");
		refreshBuckets();
	} catch (e) { status(`Error: ${e.message}`); }
	step.textContent = "";
	delete $("#add-hashes").dataset.busy;
	updateRequires();
};

refreshBuckets().catch((e) => status(`Buckets: ${e.message}`));
