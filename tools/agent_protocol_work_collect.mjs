/** Native source collection derived from the frozen compatibility collector.
 * Retain its complete observations and identity checks. Bound the materialized
 * tree independently of uncached payloads retained in memory in one session.
 */
import {connectorFailure, connectorPayload, collectPreflight}
  from './agent_protocol_core/compat/legacy/tools/agent_protocol_work_collect.mjs';
export {connectorFailure, connectorPayload, collectPreflight};
export {createWorkConnector, createEvidenceCollector}
  from './agent_protocol_core/compat/legacy/tools/agent_protocol_work_collect.mjs';
export {collectLifecycle} from './agent_protocol_core/tools/collect.mjs';

const MAX_SOURCE_BYTES = 2 * 1024 ** 3;
const MAX_DOWNLOAD_BYTES = 512 * 1024 ** 2;

/** Read-only Work collector. Dependencies are supplied by the authorized host.
 * fetchJson(url): decoded JSON from the real GitHub connector GET tool.
 * fetchFile(args): optional typed connector file tool; immutable ref + base64.
 * saveBlob(sha, response): stores base64 bytes for mandatory offline verification.
 * hasBlob(sha): optional verified content-addressed cache; never skips final hashing.
 * This module has no token, HTTP client, publication or process API.
 */
export async function collectSource({repository, fetchJson, saveBlob,
  fetchFile = null, hasBlob = async () => false, readTree = null,
  now = () => new Date().toISOString(), maxCalls = 2000,
  persistObservation = null, progress = null}) {
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repository)) throw Error("invalid repository");
  if (!Number.isInteger(maxCalls) || maxCalls < 1 || maxCalls > 10000) throw Error("invalid connector call budget");
  if (typeof fetchJson !== "function" || typeof saveBlob !== "function") throw Error("connector host capabilities required");
  if (fetchFile !== null && typeof fetchFile !== "function") throw Error("invalid file connector capability");
  if (persistObservation !== null && typeof persistObservation !== "function") throw Error("invalid persistence capability");
  if (progress !== null && typeof progress !== "function") throw Error("invalid progress capability");
  if (readTree !== null && typeof readTree !== "function") throw Error("invalid tree reader");
  const prefix = `https://api.github.com/repos/${repository}`;
  let calls = 0;
  const observations = [];
  async function get(suffix) {
    if (++calls > maxCalls) throw Error("bounded connector call budget exhausted");
    const url = prefix + suffix;
    let response;
    try { response = await fetchJson(url); }
    catch (error) {
      if (persistObservation) await persistObservation({url, observed_at:now(), status:"UNKNOWN",
        response:error.connectorResponse ?? null, failure:error.failure || connectorFailure(error)});
      throw error;
    }
    const observation = {url, observed_at: now(), response};
    if (persistObservation) await persistObservation(observation);
    if (!response || typeof response !== "object" || response.error || Number(response.status) >= 400) {
      throw Error("connector observation unavailable; no inferred success");
    }
    observations.push(observation);
    return observation;
  }
  async function getTree(sha, recursive = false) {
    if (!readTree) return get(`/git/trees/${sha}${recursive ? "?recursive=1" : ""}`);
    if (calls >= maxCalls) throw Error("bounded connector call budget exhausted");
    const {observation, reused} = await readTree(sha, recursive);
    if (observation.url !== `${prefix}/git/trees/${sha}${recursive ? "?recursive=1" : ""}` ||
        observation.response?.sha !== sha) throw Error("tree reader identity mismatch");
    if (!reused) calls++;
    observations.push(observation); // original timestamp, including on reuse
    return observation;
  }
  const metadata = await get("");
  if (metadata.response.full_name !== repository || !metadata.response.default_branch) throw Error("repository identity mismatch");
  const branch = metadata.response.default_branch;
  const ref = `/git/ref/heads/${branch.split("/").map(encodeURIComponent).join("/")}`;
  const before = await get(ref);
  const commit = before.response.object?.sha;
  if (!/^[0-9a-f]{40}$/.test(commit || "") || before.response.object.type !== "commit" ||
      before.response.ref !== "refs/heads/" + branch) throw Error("invalid commit identity");
  const commitObservation = await get(`/git/commits/${commit}`);
  const treeSha = commitObservation.response.tree?.sha;
  if (commitObservation.response.sha !== commit || !/^[0-9a-f]{40}$/.test(treeSha || "")) throw Error("commit/tree identity mismatch");
  let tree = (await getTree(treeSha, true)).response;
  if (tree.truncated === true) {
    const queue = [{sha: treeSha, path: "", ancestors: []}];
    const entries = [];
    for (let index = 0; index < queue.length; index++) {
      const node = queue[index];
      if (node.ancestors.includes(node.sha)) throw Error("recursive tree cycle");
      const part = (await getTree(node.sha)).response;
      if (part.sha !== node.sha || part.truncated !== false || !Array.isArray(part.tree)) throw Error("incomplete subtree");
      for (const entry of part.tree) {
        if (typeof entry.path !== "string" || entry.path.includes("/") || ["", ".", ".."].includes(entry.path)) throw Error("invalid subtree path");
        const path = node.path ? node.path + "/" + entry.path : entry.path;
        entries.push({...entry, path});
        if (entries.length > 100000) throw Error("tree entry budget exceeded");
        if (entry.type === "tree") queue.push({sha: entry.sha, path, ancestors: [...node.ancestors, node.sha]});
      }
    }
    tree = {sha: treeSha, truncated: false, tree: entries};
  }
  if (tree.sha !== treeSha || tree.truncated !== false || !Array.isArray(tree.tree)) throw Error("incomplete tree");
  if (tree.tree.length > 100000) throw Error("tree entry budget exceeded");
  const blobs = new Map();
  let total = 0;
  for (const entry of tree.tree) {
    if (typeof entry.path !== "string" || entry.path.includes("\\") || entry.path.includes("\0") ||
        entry.path.split("/").some(part => ["", ".", ".."].includes(part))) throw Error("invalid source path");
    if (!((entry.type === "blob" && ["100644", "100755"].includes(entry.mode)) ||
          (entry.type === "tree" && entry.mode === "040000"))) throw Error("symlink/submodule adapter unavailable");
    if (!/^[0-9a-f]{40}$/.test(entry.sha || "")) throw Error("invalid tree object identity");
    if (entry.type === "blob") {
      if (!Number.isInteger(entry.size) || entry.size < 0 || entry.size > 100 * 1024 * 1024) throw Error("blob size limit");
      total += entry.size;
      if (total > MAX_SOURCE_BYTES) throw Error("source size limit");
      if (blobs.has(entry.sha) && blobs.get(entry.sha).size !== entry.size) {
        throw Error("inconsistent blob size");
      }
      blobs.set(entry.sha, entry);
    }
  }
  let downloaded = 0, cached = 0, uncachedBytes = 0;
  for (const [sha, entry] of blobs) {
    if (await hasBlob(sha)) { cached++; continue; }
    uncachedBytes += entry.size;
    if (uncachedBytes > MAX_DOWNLOAD_BYTES) {
      throw Error("download size limit; resume with verified cached blobs");
    }
    let blob;
    if (fetchFile) {
      if (++calls > maxCalls) throw Error("bounded connector call budget exhausted");
      const args = {repository_full_name: repository, path: entry.path, ref: commit, encoding: "base64"};
      let response;
      try { response = await fetchFile(args); }
      catch (error) {
        if (persistObservation) await persistObservation({tool:"github_fetch_file", arguments:args,
          observed_at:now(), status:"UNKNOWN", response:error.connectorResponse ?? null,
          failure:error.failure || connectorFailure(error)});
        throw error;
      }
      const observation = {tool: "github_fetch_file", arguments: args, observed_at: now(), response};
      if (persistObservation) await persistObservation(observation);
      observations.push(observation);
      blob = connectorPayload(response);
    } else {
      blob = (await get(`/git/blobs/${sha}`)).response;
    }
    // A decoded-text tool result is not the raw GitHub blob API. Never guess an
    // encoding or manufacture original bytes from it. Typed file reads preserve
    // their actual envelope above; this size comes independently from the tree.
    blob = checkedBase64(blob, entry);
    await saveBlob(sha, blob);
    downloaded++;
    if (progress) await progress({phase:"SOURCE", calls, downloaded_blobs:downloaded,
      cached_blobs:cached, total_blobs:blobs.size, push_qualified:false});
  }
  const after = await get(ref);
  if (after.response.object?.sha !== commit || after.response.object?.type !== "commit") throw Error("default moved during acquisition");
  return {
    snapshot: {schema: "agent-work-source/v1", repository, commit_sha: commit, tree_sha: treeSha, tree},
    anchor: {default_branch: branch, repository: metadata, before, commit: commitObservation, after},
    acquisition: {calls, downloaded_blobs: downloaded, cached_blobs: cached,
      observations, authentication: "AUTHORIZED_HOST_RESPONSIBILITY", push_qualified: false},
  };
}

function checkedBase64(blob, entry) {
  if (blob.sha !== entry.sha || blob.encoding !== "base64" || typeof blob.content !== "string") {
    throw Error(`lossless blob unavailable: ${entry.path}; use github_fetch_file with encoding=base64 and the exact commit ref`);
  }
  // GitHub inserts CR/LF into base64; other whitespace and malformed padding fail.
  const encoded = blob.content.replace(/[\r\n]/g, "");
  if (!/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(encoded)) {
    throw Error(`invalid base64: ${entry.path}`);
  }
  const size = encoded.length / 4 * 3 - (encoded.endsWith("==") ? 2 : encoded.endsWith("=") ? 1 : 0);
  if (size !== entry.size || (blob.size !== undefined && blob.size !== entry.size)) {
    throw Error(`lossless blob size mismatch: ${entry.path}; empty/truncated content cannot be repaired`);
  }
  // Final Git blob/subtree/root rehashing by agent_protocol_work_source.py remains
  // mandatory, including for cache hits. This normalization grants no authority.
  return {sha: entry.sha, encoding: "base64", size: entry.size, content: blob.content};
}

export async function collectWorkSession(options) {
  const source = await collectSource(options);
  const observations = await collectPreflight(options);
  if (observations.default_branch.status !== "OBSERVED" ||
      observations.default_branch.response?.name !== source.anchor.default_branch ||
      observations.default_branch.response?.commit?.sha !== source.snapshot.commit_sha) {
    throw Error("default moved or unavailable before local preflight");
  }
  return {...source, observations, local_preflight: "NOT_RUN", push_qualified: false};
}
