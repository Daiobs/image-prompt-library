"""Derived-turn CAS identity and pre-answer task seed are different contracts."""
import copy
import json

from backend.services import agent_editing_task as editing, agent_task_state as tasks


def source_branch(body):
    return body.derivedFromRoundId if body.origin != 'send' and body.derivedFromRoundId else body.parentRoundId


def branch_revision(drafts, round_data):
    key = editing.branch_key(round_data['id'])
    saved = drafts.get(key)
    state = (saved.get('taskContext') if isinstance(saved, dict) else None) if key in drafts else round_data.get('taskContext')
    return (state or {}).get('revision', 0)


def input_state(editing_task, context):
    # Stored before the answer changes state. No response output or history copy.
    return {'version': 1, 'editingTask': copy.deepcopy(editing_task), 'taskContext': copy.deepcopy(context)}


def _manual_overlay(seed, observed, saved, branch_id):
    """Carry explicit source-branch user edits, never the replaced model answer."""
    before = observed or {}
    if saved.get('taskId') != before.get('taskId'):
        return copy.deepcopy(saved)  # An explicit user-created independent task.
    value = copy.deepcopy(seed) if seed else tasks.new('', branch_id)
    for key in ('target', 'auxiliaries', 'taskType', 'targetExplicit', 'unresolvedItems', 'historyDependencies'):
        if saved.get(key) != before.get(key):
            value[key] = copy.deepcopy(saved.get(key))
    if any(saved.get(key) != before.get(key) for key in ('target', 'auxiliaries')):
        # A binding is a complete target/auxiliary contract. The source may
        # already have been image_edit while its pre-answer seed was chat (or
        # absent on a legacy first round). Keeping only changed fields would
        # lose an unchanged target/type and discard the explicit user choice.
        for key in ('target', 'auxiliaries', 'taskType', 'targetExplicit'):
            value[key] = copy.deepcopy(saved.get(key))
    old_prompts = {p['id']: p for p in before.get('promptVersions', [])}
    for prompt in saved.get('promptVersions', []):
        if prompt == old_prompts.get(prompt['id']):
            continue
        if prompt.get('confirmedBy') != 'user' and prompt.get('source', {}).get('kind') != 'user':
            continue
        value['promptVersions'] = [p for p in value['promptVersions'] if p['id'] != prompt['id']]
        value['promptVersions'].append(copy.deepcopy(prompt))
    ids = {p['id'] for p in value['promptVersions']}
    for key in ('selectedPromptVersionId', 'workingPromptVersionId'):
        if saved.get(key) != before.get(key) and saved.get(key) in ids:
            value[key] = saved[key]
    old_constraints = {c['id']: c for c in before.get('constraints', [])}
    for constraint in saved.get('constraints', []):
        if constraint != old_constraints.get(constraint['id']):
            value['constraints'] = [c for c in value['constraints'] if c['id'] != constraint['id']]
            value['constraints'].append(copy.deepcopy(constraint))
    return tasks.refresh(value)


def submission_seed(conversation, rounds, body, original_request=None):
    if body.origin == 'send' or not body.derivedFromRoundId:
        return (editing.current_task(conversation, rounds, body.parentRoundId),
                tasks.current(conversation, rounds, body.parentRoundId))
    source = next(r for r in rounds if r['id'] == body.derivedFromRoundId)
    stored = source.get('_taskInputState')
    drafts = json.loads(conversation['editing_tasks'])
    saved = drafts.get(editing.branch_key(source['id']))
    saved_context = saved.get('taskContext') if isinstance(saved, dict) else None
    if source.get('kind') == 'prompt_execution':
        # A direct execution has no assistant answer. Its task is the accepted
        # input with dispatch receipts appended. Exclude the replaced operation.
        recipe = source['directRecipe']
        original = source['taskContext']
        state = copy.deepcopy(original)
        state.update(branchRoundId=body.parentRoundId, revision=recipe['taskRevision'])
        binding = original_request['frozen'].get('_recipeBranch')
        if binding:
            available = {**source.get('_taskPromptArchive', {}), **{p['id']: p for p in state['promptVersions']}}
            state['promptVersions'] = [copy.deepcopy(available[pid]) for pid in binding['promptIds']]
            state['executedPromptVersionId'] = binding['executedPromptVersionId']
        else:
            state['promptVersions'] = [p for p in state['promptVersions'] if
                (p.get('execution') or {}).get('promptVersionId') != recipe['promptVersionId']]
            if not any(p['id'] == state['executedPromptVersionId'] for p in state['promptVersions']):
                state['executedPromptVersionId'] = None
        if saved_context:
            state = _manual_overlay(state, original, saved_context, body.parentRoundId)
        # Keep manual text edits, but only the submitted attachments authorize
        # images. The verified recipe supplies roles only for its exact order.
        if [r.model_dump(exclude_none=True) for r in body.refs] != [r['source'] for r in recipe['references']]:
            # A changed attachment set requires fresh roles. Never reinstate a
            # removed target through the original task's hidden bindings.
            state.update(target=None, auxiliaries=[], targetExplicit=False, pendingUserTask=False)
            if state['taskType'] == 'image_edit':
                state['taskType'] = 'chat'
        else:
            state.update(target=copy.deepcopy(original.get('target')), auxiliaries=copy.deepcopy(original['auxiliaries']),
                         targetExplicit=bool(original.get('target')), taskType=original['taskType'], pendingUserTask=False)
        return tasks.project_editing(state), state
    elif isinstance(stored, dict) and stored.get('version') == 1:
        edit, state = copy.deepcopy(stored.get('editingTask')), copy.deepcopy(stored.get('taskContext'))
    else:
        # Legacy: original request history froze the ancestors before this
        # answer. Do not seed from the mutable source answer or current leaf.
        parent = next((r for r in (original_request or {}).get('history', []) if r['id'] == body.parentRoundId), None)
        edit, state = (copy.deepcopy((parent or {}).get('editingTask')),
                       copy.deepcopy((parent or {}).get('taskContext')))
    if saved_context:
        state = _manual_overlay(state, source.get('taskContext'), saved_context, body.parentRoundId)
        edit = tasks.project_editing(state, edit)
    elif isinstance(saved, dict) and saved.get('_kind') != tasks.ENVELOPE:
        edit, state = copy.deepcopy(saved), None
    return edit, state
