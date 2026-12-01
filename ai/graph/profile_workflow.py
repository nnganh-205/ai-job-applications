"""Luồng trích xuất CV, tạo hồ sơ qua chat và bổ sung hồ sơ theo JD."""

from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ai.agents.profile_agent import (
    assign_profile_metadata,
    build_source_evidence,
    confirmation_evidence,
    extract_profile,
    validate_against_source,
)
from ai.agents.profile_agent import ask_about_gap, draft_update
from backend.app.core.workspace import graph_config
from backend.app.db import profile_repository, workflow_repository as records
from backend.app.db.checkpoints import get_checkpointer
from backend.app.db.profile_repository import save_master_profile
from backend.app.db.profile_revision_repository import (
    RevisionConflict,
    commit_revision,
    current_revision,
)
from backend.app.schemas.profile import MasterProfile
from backend.app.schemas.profile_update import SessionAction
from backend.app.services.profiles.document_reader import read_cv


class ProfileState(TypedDict, total=False):
    thread_id: str
    filename: str
    file_bytes: bytes
    resume_text: str
    profile: dict
    warnings: list[str]
    status: str
    evidence: list[dict]


def parse_cv_node(state: ProfileState) -> ProfileState:
    text = state.get('resume_text')
    return {"resume_text": text if text is not None else read_cv(state["filename"], state["file_bytes"]), "file_bytes": b''}


def extract_profile_node(state: ProfileState) -> ProfileState:
    profile = extract_profile(state["resume_text"])
    return {"profile": profile.model_dump()}


def validate_profile_node(state: ProfileState) -> ProfileState:
    profile = MasterProfile.model_validate(state["profile"])
    warnings = validate_against_source(profile, state["resume_text"])
    evidence = build_source_evidence(profile, state["resume_text"], state["thread_id"])
    return {"warnings": warnings, "evidence": [item.model_dump() for item in evidence], "status": "pending_confirmation"}


def human_confirmation_node(state: ProfileState) -> ProfileState:
    # Graph dừng tại đây; API confirm sẽ resume bằng profile người dùng đã sửa.
    confirmed_profile = interrupt({"profile": state["profile"], "warnings": state["warnings"], "evidence": state.get("evidence", [])})
    profile = assign_profile_metadata(MasterProfile.model_validate(confirmed_profile), preserve_ids=True)
    evidence = confirmation_evidence(profile, state["resume_text"], state["thread_id"])
    warnings = validate_against_source(profile, state["resume_text"])
    return {"profile": profile.model_dump(), "evidence": [item.model_dump() for item in evidence], "warnings": warnings, "status": "confirmed"}


def save_profile_node(state: ProfileState) -> ProfileState:
    # thread_id được LangGraph dùng để resume và được API đưa vào state khi xác nhận.
    save_master_profile(
        state["thread_id"], MasterProfile.model_validate(state["profile"]),
        evidence=state.get("evidence", []), warnings=state.get("warnings", []),
        source_text=state["resume_text"], source_filename=state["filename"],
    )
    return {"status": "confirmed"}


def build_profile_graph():
    builder = StateGraph(ProfileState)
    builder.add_node("parse_cv", parse_cv_node)
    builder.add_node("extract_profile", extract_profile_node)
    builder.add_node("validate_profile", validate_profile_node)
    builder.add_node("human_confirmation", human_confirmation_node)
    builder.add_node("save_profile", save_profile_node)
    builder.add_edge(START, "parse_cv")
    builder.add_edge("parse_cv", "extract_profile")
    builder.add_edge("extract_profile", "validate_profile")
    builder.add_edge("validate_profile", "human_confirmation")
    builder.add_edge("human_confirmation", "save_profile")
    builder.add_edge("save_profile", END)
    return builder.compile(checkpointer=get_checkpointer())


profile_graph = build_profile_graph()


def start_extraction(filename: str, file_bytes: bytes, thread_id: str) -> ProfileState:
    config = graph_config(thread_id)
    state = {"filename": filename, "resume_text": read_cv(filename, file_bytes), "thread_id": thread_id}
    profile_graph.invoke(state, config=config)
    return profile_graph.get_state(config).values


def confirm_extraction(thread_id: str, profile: MasterProfile) -> ProfileState:
    config = graph_config(thread_id)
    current_state = profile_graph.get_state(config).values
    if not current_state or current_state.get("status") != "pending_confirmation":
        raise ValueError("Không tìm thấy phiên trích xuất đang chờ xác nhận")
    result = profile_graph.invoke(Command(resume=profile.model_dump()), config=config)
    return result


class BuildState(TypedDict, total=False):
    session_id: str
    mode: str
    status: str
    action_id: str
    question: str
    messages: list[dict]
    source: str
    profile: dict
    profile_id: str
    warnings: list[str]
    approved: bool
    finished: bool


def collect(state: BuildState):
    action = SessionAction.model_validate(interrupt({"action_id": state["action_id"], "question": state["question"]}))
    if action.decision == "finish":
        return {"status": "cancelled", "finished": True}
    messages = [*state.get("messages", []), {"role": "user", "content": action.message}]
    source = "\n\n".join(item["content"] for item in messages if item["role"] == "user")
    return {"messages": messages, "source": source}


def extract(state: BuildState):
    profile = extract_profile(state["source"])
    warnings = validate_against_source(profile, state["source"])
    return {"profile": profile.model_dump(), "warnings": warnings, "status": "pending_approval",
            "action_id": f"{state['session_id']}:{len(state['messages'])}:approve"}


def review(state: BuildState):
    action = SessionAction.model_validate(interrupt({"action_id": state["action_id"], "profile": state["profile"], "warnings": state["warnings"]}))
    if action.decision == "approve":
        profile = assign_profile_metadata(action.profile or MasterProfile.model_validate(state["profile"]), preserve_ids=True)
        return {"profile": profile.model_dump(), "approved": True}
    if action.decision == "finish":
        return {"finished": True, "approved": False, "status": "cancelled"}
    return {"approved": False, "status": "pending_answer", "action_id": f"{state['session_id']}:{len(state['messages'])}:message",
            "question": "Bạn muốn bổ sung hoặc đính chính thông tin nào? Chỉ nêu kinh nghiệm và thông tin có thật."}


def save(state: BuildState):
    profile = MasterProfile.model_validate(state["profile"])
    # Deterministic ID: resuming after a crash cannot create a second profile.
    from backend.app.db import profile_repository
    existing = profile_repository.load_profile_record(state["session_id"], profile_repository.DEFAULT_STORAGE_DIR)
    if existing is None:
        save_master_profile(state["session_id"], profile, profile_repository.DEFAULT_STORAGE_DIR, source_text=state["source"], source_filename="chat",
                            evidence=confirmation_evidence(profile, state["source"], state["session_id"]))
    elif existing.profile != profile:
        raise ValueError("Phiên đã lưu hồ sơ khác; không ghi đè")
    return {"profile_id": state["session_id"], "status": "completed"}


def build_chat_graph(checkpointer=None):
    graph = StateGraph(BuildState)
    for name, function in (("collect", collect), ("extract", extract), ("review", review), ("save", save)):
        graph.add_node(name, function)
    graph.add_edge(START, "collect")
    graph.add_conditional_edges("collect", lambda state: END if state.get("finished") else "extract")
    graph.add_edge("extract", "review")
    graph.add_conditional_edges("review", lambda state: END if state.get("finished") else "save" if state.get("approved") else "collect")
    graph.add_edge("save", END)
    return graph.compile(checkpointer=checkpointer if checkpointer is not None else get_checkpointer())


chat_graph = build_chat_graph()


class UpdateState(TypedDict, total=False):
    session_id: str
    mode: str
    profile_id: str
    root_id: str
    posting_id: str
    queue: list[dict]
    index: int
    status: str
    action_id: str
    question: str
    answer: dict
    proposal: dict | None
    changed_paths: list[str]
    messages: list[dict]
    warnings: list[str]
    attempt: int
    retry_question: bool


def generate_question(state: UpdateState):
    target = state["queue"][state["index"]]
    question = ask_about_gap(target)
    attempt = state.get("attempt", 0) + 1
    return {"question": question, "action_id": f"{state['session_id']}:{state['index']}:{attempt}:answer", "attempt": attempt, "retry_question": False,
            "status": "pending_answer", "proposal": None, "changed_paths": [],
            "messages": [*state.get("messages", []), {"role": "assistant", "content": question}]}


def receive_answer(state: UpdateState):
    answer = SessionAction.model_validate(interrupt({"action_id": state["action_id"], "question": state["question"]}))
    return {"answer": answer.model_dump(), "messages": [*state["messages"], {"role": "user", "content": answer.message or answer.decision}]}


def propose(state: UpdateState):
    answer = SessionAction.model_validate(state["answer"])
    target = state["queue"][state["index"]]
    if answer.decision == "no":
        records.put("answers", records.answer_key(state["root_id"], target), {"decision": "no", "target": target, "session_id": state["session_id"]})
        return {"proposal": None}
    if answer.decision != "yes":
        return {"proposal": None}
    if current_revision(state["profile_id"]) != state["profile_id"]:
        raise RevisionConflict("Hồ sơ đã thay đổi; tải revision mới để tránh ghi đè")
    record = profile_repository.load_profile_record(state["profile_id"], profile_repository.DEFAULT_STORAGE_DIR)
    try:
        proposed, paths = draft_update(record.profile, target, answer)
    except ValueError as error:
        return {"proposal": None, "retry_question": True, "warnings": [str(error)]}
    return {"proposal": proposed.model_dump(), "changed_paths": paths,
            "action_id": f"{state['session_id']}:{state['index']}:{state['attempt']}:approve", "status": "pending_approval"}


def approve(state: UpdateState):
    decision = SessionAction.model_validate(interrupt({"action_id": state["action_id"], "proposed_profile": state["proposal"], "changed_paths": state["changed_paths"]}))
    if decision.decision != "approve":
        return {"proposal": None}
    from backend.app.schemas.profile import MasterProfile
    answer = SessionAction.model_validate(state["answer"])
    revision = commit_revision(state["profile_id"], MasterProfile.model_validate(state["proposal"]),
                               session_id=state["session_id"], action_id=state["action_id"],
                               changed_paths=state["changed_paths"], quote=answer.message)
    target = state["queue"][state["index"]]
    records.put("answers", records.answer_key(state["root_id"], target), {"decision": "yes", "target": target, "session_id": state["session_id"], "profile_id": revision})
    return {"profile_id": revision, "proposal": None,
            "messages": [*state["messages"], {"role": "assistant", "content": "Đã lưu revision sau xác nhận của bạn. Hồ sơ gốc được giữ nguyên."}]}


def advance(state: UpdateState):
    index = state["index"] + 1
    finished = state["answer"]["decision"] == "finish" or index >= len(state["queue"])
    return {"index": index, "status": "completed" if finished else "running", "proposal": None, "changed_paths": []}


def build_update_graph(checkpointer=None):
    graph = StateGraph(UpdateState)
    for name, function in (("question", generate_question), ("answer", receive_answer), ("propose", propose), ("approve", approve), ("next", advance)):
        graph.add_node(name, function)
    graph.add_edge(START, "question")
    graph.add_edge("question", "answer")
    graph.add_edge("answer", "propose")
    graph.add_conditional_edges("propose", lambda state: "question" if state.get("retry_question") else "approve" if state.get("proposal") else "next")
    graph.add_edge("approve", "next")
    graph.add_conditional_edges("next", lambda state: END if state["status"] == "completed" else "question")
    return graph.compile(checkpointer=checkpointer if checkpointer is not None else get_checkpointer())


update_graph = build_update_graph()
