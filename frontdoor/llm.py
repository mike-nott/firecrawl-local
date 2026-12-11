"""LLM bridge for the front door: the server's own models (config/models.json) answer Firecrawl's AI formats
(json, summary, question/query, highlights), /v2/extract and /v2/classify. Standard library only.

Models are discovered, not assumed: every minute each model server's /v1/models is read, and a model counts as up
when one of the ids it serves matches the model's "serves" pattern. A request names a model or says "auto"; a model
that is down (or fails) hands over to its fallback, and every reply says which model answered.
"""
import json, os, re, socket, threading, time, urllib.error, urllib.request

MODELS_FILE = os.environ.get("MODELS_FILE", "/config/models.json")
KEYS_FILE = os.environ.get("LLM_KEYS_FILE", "/secrets/llm_keys.env")
REFRESH_S = 60
CHARS_PER_TOKEN = 3.0      # conservative for markdown; a page that does not fit is cut, and the reply says so
MAX_INPUT_CHARS = 400_000  # keeps calls quick even on million-token models
PROMPT_TOKENS = 1500       # room for instructions, schema and question
KINDS = ("chat", "systemone")


class LLMError(Exception):
    """reason: llm_unavailable (nothing up), llm_failed (models answered badly) or llm_bad_request."""

    def __init__(self, reason, message, meta=None):
        super().__init__(message)
        self.reason, self.message, self.meta = reason, message, meta or {}


def _env_file(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and not k.startswith("#"):
                    out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def strip_thinking(text):
    text = re.sub(r"(?is)<think>.*?</think>", "", text or "")
    if "</think>" in text:  # some templates open the block in the prompt, so only the close tag is in the reply
        text = text.split("</think>", 1)[1]
    return text.strip()


def parse_json(text):
    t = strip_thinking(text)
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t.strip(), flags=re.I)
    try:
        return json.loads(t)
    except ValueError:
        pass
    starts = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON object in the reply")
    s = min(starts)
    e = max(t.rfind("}"), t.rfind("]"))
    return json.loads(t[s:e + 1])


class Bridge:
    def __init__(self, path=MODELS_FILE, keys_path=KEYS_FILE):
        self.path = path
        self.error = None
        self.models, self.auto = {}, []
        try:
            with open(path, encoding="utf-8") as f:
                conf = json.load(f)
            for name, m in (conf.get("models") or {}).items():
                if not isinstance(m, dict) or not m.get("url"):
                    continue
                kind = m.get("kind", "chat")
                if kind not in KINDS:
                    continue
                self.models[name] = {"url": m["url"].rstrip("/"), "kind": kind, "serves": m.get("serves") or ".*",
                                     "fallback": m.get("fallback"), "good_for": m.get("good_for") or "",
                                     "api_key_env": m.get("api_key_env")}
            self.auto = [n for n in (conf.get("auto") or []) if n in self.models]
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            self.error = f"{path}: {e}"
        self.keys = _env_file(keys_path)
        self.state = {n: {"up": False, "served": None, "context": None, "checked": None, "error": "not checked yet"}
                      for n in self.models}
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.thread = None

    @property
    def enabled(self):
        return bool(self.models)

    def chat_enabled(self):
        return any(m["kind"] == "chat" for m in self.models.values())

    def classify_enabled(self):
        return any(m["kind"] == "systemone" for m in self.models.values())

    # -------------------------------------------------------------- discovery
    def _headers(self, name):
        env = self.models[name].get("api_key_env")
        key = self.keys.get(env) if env else None
        return {"Authorization": f"Bearer {key}"} if key else {}

    def refresh(self):
        by_url = {}
        for n, m in self.models.items():
            by_url.setdefault(m["url"], []).append(n)
        for url, names in by_url.items():
            ids, err = None, None
            try:
                req = urllib.request.Request(url + "/models", headers=self._headers(names[0]))
                with urllib.request.urlopen(req, timeout=3) as r:
                    ids = [(d.get("id"), d.get("max_model_len")) for d in json.loads(r.read()).get("data") or []]
            except (OSError, ValueError, urllib.error.URLError) as e:
                err = f"{type(e).__name__}: {e}"[:200]
            now = time.time()
            with self.lock:
                for n in names:
                    st = self.state[n]
                    st["checked"] = now
                    if ids is None:
                        st.update(up=False, error=err)
                        continue
                    hit = next(((i, c) for i, c in ids if i and re.search(self.models[n]["serves"], i)), None)
                    if hit:
                        st.update(up=True, served=hit[0], context=hit[1], error=None)
                    else:
                        st.update(up=False, error="serving " + (", ".join(i for i, _ in ids if i) or "nothing")
                                  + f", which does not match '{self.models[n]['serves']}'")

    def start(self):
        if not self.enabled or self.thread:
            return

        def loop():
            while True:
                try:
                    self.refresh()
                except Exception:  # noqa: BLE001  (discovery must never stop)
                    pass
                self.wake.wait(REFRESH_S)
                self.wake.clear()

        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def mark_down(self, name, err):
        with self.lock:
            self.state[name].update(up=False, error=err[:200], checked=time.time())
        self.wake.set()

    # -------------------------------------------------------------- choosing
    def candidates(self, requested, kind):
        """Models to try, in order: a named model then its fallback chain; or the auto list. Down models are
        skipped. Raises LLMError for an unknown name or when nothing is up."""
        req = (str(requested).strip().lower() if requested else "") or "auto"
        if req == "auto":
            # the auto list, or (when it names none of this kind) every model of this kind
            order = [n for n in self.auto if self.models[n]["kind"] == kind] or \
                    [n for n, m in self.models.items() if m["kind"] == kind]
            if not order:
                raise LLMError("llm_unavailable", f"no {kind} model is configured on this server")
        elif req in self.models:
            if self.models[req]["kind"] != kind:
                raise LLMError("llm_bad_request", f"model '{req}' is a {self.models[req]['kind']} model; "
                                                  f"this needs a {kind} model")
            order, n = [], req
            while n and n in self.models and n not in order:
                order.append(n)
                n = self.models[n].get("fallback")
        else:
            names = [n for n, m in self.models.items() if m["kind"] == kind]
            raise LLMError("llm_bad_request", f"unknown model '{req}'; available: auto, {', '.join(names)}")
        with self.lock:
            up = [n for n in order if self.state[n]["up"]]
        if not up:
            raise LLMError("llm_unavailable", "no model is available for this right now: "
                           + "; ".join(f"{n}: {self.state[n]['error']}" for n in order), {"requested": req})
        return req, up

    def fit(self, name, text, reserve_tokens):
        ctx = self.state[name].get("context") or 16384
        room = int(max(1000, ctx - reserve_tokens - PROMPT_TOKENS) * CHARS_PER_TOKEN)
        room = min(room, MAX_INPUT_CHARS)
        return (text, False) if len(text) <= room else (text[:room], True)

    # -------------------------------------------------------------- calls
    def _post(self, name, path, body, timeout):
        req = urllib.request.Request(self.models[name]["url"] + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **self._headers(name)})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def chat(self, requested, system, user_text, page_text="", *, schema=None, want_json=False, think=False):
        """-> (str or parsed JSON, meta). page_text is cut to fit each model's context."""
        req, order = self.candidates(requested, "chat")
        think = bool(think)
        max_tokens = 16384 if think else 4096
        meta = {"requested": req, "think": think}
        errors = []
        for i, name in enumerate(order):
            t0 = time.time()
            page, cut = self.fit(name, page_text, max_tokens)
            content = user_text + (f"\n\n{page}" if page else "")
            messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
            body = {"model": self.state[name]["served"], "messages": messages, "temperature": 0,
                    "max_tokens": max_tokens, "chat_template_kwargs": {"enable_thinking": think, "thinking": think}}
            if schema and not think:
                body["response_format"] = {"type": "json_schema", "json_schema": {"name": "result", "schema": schema}}
            usage = {"prompt_tokens": 0, "completion_tokens": 0}
            try:
                out = None
                for attempt in range(2):
                    try:
                        j = self._post(name, "/chat/completions", body, 300 if think else 120)
                    except urllib.error.HTTPError as e:
                        if e.code == 400 and "response_format" in body:  # the server can't enforce schemas: ask instead
                            body.pop("response_format")
                            j = self._post(name, "/chat/completions", body, 300 if think else 120)
                        else:
                            raise
                    for k in usage:
                        usage[k] += int((j.get("usage") or {}).get(k) or 0)
                    text = (((j.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
                    if not (schema or want_json):
                        out = strip_thinking(text)
                        break
                    try:
                        out = parse_json(text)
                        break
                    except ValueError as e:
                        if attempt:
                            raise LLMError("llm_failed", f"{name} did not return valid JSON ({e})")
                        body["messages"] = messages + [{"role": "assistant", "content": text[:4000]},
                                                       {"role": "user", "content": f"That was not valid JSON ({e}). "
                                                        "Reply with the JSON object only."}]
                meta.update(model=name, served=self.state[name]["served"], seconds=round(time.time() - t0, 2),
                            input_tokens=usage["prompt_tokens"], output_tokens=usage["completion_tokens"])
                if cut:
                    meta["truncated"] = True
                if i:
                    meta["fallback_from"] = order[0] if req == "auto" else req
                    meta["fallback_errors"] = errors
                return out, meta
            except LLMError as e:
                errors.append(f"{name}: {e.message}")
            except urllib.error.HTTPError as e:
                errors.append(f"{name}: HTTP {e.code}")
                if e.code >= 500:
                    self.mark_down(name, f"HTTP {e.code}")
            except (OSError, ValueError, socket.timeout) as e:
                errors.append(f"{name}: {type(e).__name__}")
                self.mark_down(name, f"{type(e).__name__}: {e}")
        raise LLMError("llm_failed", "; ".join(errors) or "no model answered", meta)

    def systemone(self, requested, state_text, questions):
        req, order = self.candidates(requested, "systemone")
        meta, errors = {"requested": req}, []
        for i, name in enumerate(order):
            t0 = time.time()
            text, cut = self.fit(name, state_text, 512)
            try:
                j = self._post(name, "/systemone", {"model": self.state[name]["served"], "state": text,
                                                    "questions": questions}, 60)
                meta.update(model=name, served=self.state[name]["served"], seconds=round(time.time() - t0, 2),
                            input_tokens=int((j.get("usage") or {}).get("input_tokens") or 0), output_tokens=0)
                if cut:
                    meta["truncated"] = True
                if i:
                    meta["fallback_from"] = order[0]
                return j.get("answers") or {}, meta
            except urllib.error.HTTPError as e:
                detail = e.read()[:300].decode("utf-8", "replace")
                if e.code < 500:
                    raise LLMError("llm_bad_request", f"{name} refused the questions: {detail}", meta)
                errors.append(f"{name}: HTTP {e.code}")
                self.mark_down(name, f"HTTP {e.code}")
            except (OSError, ValueError, socket.timeout) as e:
                errors.append(f"{name}: {type(e).__name__}")
                self.mark_down(name, f"{type(e).__name__}: {e}")
        raise LLMError("llm_failed", "; ".join(errors), meta)

    # -------------------------------------------------------------- reporting
    def info(self):
        out = []
        with self.lock:
            for n, m in self.models.items():
                st = self.state[n]
                out.append({"name": n, "kind": m["kind"], "up": st["up"], "served": st["served"],
                            "context": st["context"], "good_for": m["good_for"], "auto": n in self.auto,
                            "fallback": m.get("fallback"), "error": st["error"],
                            "checked": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(st["checked"]))
                            if st["checked"] else None})
        return out

    def guide(self):
        """One line per model for MCP descriptions and instructions."""
        lines = []
        for x in self.info():
            if x["kind"] != "chat":
                continue
            lines.append(f"{x['name']}{' (default)' if self.auto[:1] == [x['name']] else ''}: {x['good_for']}"
                         f"{'' if x['up'] else ' [down right now]'}")
        return "; ".join(lines)


# ------------------------------------------------------------------ prompts (instructions to the models)
SYS_EXTRACT = ("You extract information from web pages. Use only the content given. Reply with one JSON object and "
               "nothing else. Use null for anything the content does not state; never invent values.")
SYS_SUMMARY = ("You summarise web pages. Use only the page given. Write a concise summary of its main content in a "
               "few short paragraphs, in the page's own language. No preamble.")
SYS_ANSWER = ("You answer questions about a web page. Use only the page given. If the page does not answer the "
              "question, say so in one sentence. Answer in the language of the question. No preamble.")
SYS_HIGHLIGHTS = ("You find passages in a web page. Copy, word for word, the passages most relevant to the query, "
                  "each on its own line, most relevant first, at most ten. Copy only; add nothing. If nothing is "
                  "relevant, reply with an empty message.")


SYS_ASK = ("You answer a question from web pages. Use only the pages given. Reply with one JSON object: \"answer\" "
           "(short: a phrase or a sentence or two, in the language of the question), \"found\" (true if the pages "
           "answer it, even partly: e.g. several department numbers when asked for one number; then say what they "
           "are), and \"quotes\": up to 3 passages copied word for word from the pages that "
           "support the answer, each with the url of its page. Copy quotes exactly, shortest useful passage, no "
           "changes. If the pages do not answer it, set found to false, say so briefly in answer, and give no quotes. "
           "Never guess.")
ASK_SCHEMA = {"type": "object", "required": ["answer", "found", "quotes"], "properties": {
    "answer": {"type": "string"}, "found": {"type": "boolean"},
    "quotes": {"type": "array", "maxItems": 3, "items": {"type": "object", "required": ["text", "url"],
                                                          "properties": {"text": {"type": "string"},
                                                                         "url": {"type": "string"}}}}}}


def page_block(url, markdown):
    return f"<page url=\"{url}\">\n{markdown}\n</page>"


def classify_questions(questions):
    """Our classify questions -> clef's: yes_no -> noul; options -> criteria. Raises LLMError when malformed."""
    if not isinstance(questions, dict) or not questions:
        raise LLMError("llm_bad_request", "questions must be an object: {id: {type, instructions, options}}")
    out = {}
    for qid, q in questions.items():
        if not isinstance(q, dict):
            raise LLMError("llm_bad_request", f"question '{qid}' must be an object")
        t = {"yes_no": "noul", "noul": "noul", "choice": "choice", "score": "score"}.get(str(q.get("type")))
        if not t:
            raise LLMError("llm_bad_request", f"question '{qid}': type must be choice, yes_no or score")
        item = {"type": t}
        if q.get("instructions"):
            item["instructions"] = str(q["instructions"])
        opts = q.get("options", q.get("criteria"))
        if t == "choice":
            if isinstance(opts, list) and len(opts) >= 2:
                opts = {str(o): str(o) for o in opts}
            if not isinstance(opts, dict) or len(opts) < 2:
                raise LLMError("llm_bad_request", f"question '{qid}': choice needs at least two options")
            item["criteria"] = {str(k): str(v) for k, v in opts.items()}
        elif t == "score":
            if not isinstance(opts, list) or len(opts) < 2:
                raise LLMError("llm_bad_request", f"question '{qid}': score needs a list of at least two levels, "
                                                  "lowest first")
            item["criteria"] = [str(o) for o in opts]
        out[str(qid)] = item
    return out


def classify_answers(answers):
    """clef's answers -> ours (yes_no gets yes probability and a boolean; score also names the likeliest level)."""
    out = {}
    for qid, a in (answers or {}).items():
        t = a.get("type")
        if t == "noul":
            p = float(a.get("noul") or 0)
            out[qid] = {"type": "yes_no", "yes": round(p, 4), "answer": p >= 0.5}
        elif t == "score":
            probs = a.get("probabilities") or {}
            best = max(probs, key=lambda k: probs[k]) if probs else None
            out[qid] = {"type": "score", "score": a.get("score"), "level": (a.get("legend") or {}).get(best),
                        "confidence": a.get("confidence"), "probabilities": {
                            (a.get("legend") or {}).get(k, k): v for k, v in probs.items()}}
        else:
            out[qid] = {"type": "choice", "choice": a.get("choice"), "confidence": a.get("confidence"),
                        "probabilities": a.get("probabilities")}
    return out
