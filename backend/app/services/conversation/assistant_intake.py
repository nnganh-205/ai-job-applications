"""Thu thập và đối chiếu dữ kiện hội thoại."""
import hashlib
import json
import re
import unicodedata
from copy import deepcopy

from pydantic import Field, ValidationError

from ai.llm.ollama_client import OllamaError, llm_deadline, request_structured
from backend.app.db.job_posting_repository import utc_now
from backend.app.schemas.assistant import IntakeSignal, IntentDecision, ProfilePatch
from backend.app.schemas.profile import (
    Contact, Education, Experience, Involvement, MasterProfile, Project, SkillGroup, StrictModel,
)


MODELS = dict(contact=Contact, experience=Experience, project=Project, education=Education, involvement=Involvement, skills=SkillGroup)
FORBIDDEN = {'id', 'original_bullets', 'original_description', 'normalized_items'}
REMOVE = re.compile(r'\b(xóa|xoá|bỏ|remove|delete|không đưa)\b', re.I)


def blank_intake():
    profile = MasterProfile(contact={}, experience=[], project=[], education=[], involvement=[], skills=[])
    return dict(profile=profile.model_dump(mode='json'), target_role=None, skipped=[], active=True, revision=0)


def normalized(value):
    return ' '.join(unicodedata.normalize('NFC', value).casefold().split())


def supported(value, evidence):
    if isinstance(value, str):
        return bool(value.strip()) and normalized(value) in normalized(evidence)
    if isinstance(value, list):
        return bool(value) and all(isinstance(item, str) and supported(item, evidence) for item in value)
    if isinstance(value, bool):
        markers = ('đang', 'hiện tại', 'đến nay', 'tới nay', 'currently', 'present') if value else ('đã nghỉ', 'không còn', 'kết thúc', 'ended')
        return any(marker in normalized(evidence) for marker in markers)
    return value is None and bool(REMOVE.search(evidence))


def apply_updates(intake, updates, message):
    result = deepcopy(intake or blank_intake())
    rejected = 0
    changed = False
    for patch in updates:
        candidate = deepcopy(result)
        if normalized(patch.evidence) not in normalized(message):
            rejected += 1
            continue
        try:
            if patch.operation == 'remove_entry':
                if patch.section not in MODELS or patch.section == 'contact' or not REMOVE.search(patch.evidence):
                    raise ValueError('Deletion needs an explicit request')
                candidate['profile'][patch.section].pop(patch.index if patch.index is not None else -999)
            else:
                if not supported(patch.value, patch.evidence):
                    raise ValueError('Value not supported by the current user message')
                if patch.section == 'target_role':
                    if patch.value is not None and not isinstance(patch.value, str): raise ValueError('Role must be text')
                    candidate['target_role'] = patch.value
                elif patch.section == 'summary':
                    candidate['profile']['summary'] = patch.value
                else:
                    field = 'description' if patch.field == 'work' and patch.section in {'experience','project','involvement'} else patch.field
                    value = patch.value
                    if field in {'description','responsibilities','technologies','details','items'} and isinstance(value,str): value = [value]
                    if field in FORBIDDEN or field not in MODELS[patch.section].model_fields:
                        raise ValueError('Unsupported field')
                    if patch.section == 'contact':
                        entry = candidate['profile']['contact']
                    else:
                        entries = candidate['profile'][patch.section]
                        if patch.index is None or patch.index > len(entries): raise ValueError('Invalid entry')
                        if patch.index == len(entries): entries.append({})
                        entry = entries[patch.index]
                    if patch.operation == 'append':
                        if not isinstance(value, list) or not isinstance(entry.get(field, []), list):
                            raise ValueError('Only lists can be appended')
                        entry[field] = list(dict.fromkeys(entry.get(field, []) + value))
                    else:
                        entry[field] = value
            if patch.operation != 'remove_entry' and patch.value is not None:
                path = f'{patch.section}.{patch.index}.{patch.field}'
                candidate['skipped'] = [item for item in candidate.get('skipped', []) if item not in {patch.section, path}]
            candidate['profile'] = MasterProfile.model_validate(candidate['profile']).model_dump(mode='json')
        except (ValueError, IndexError, KeyError, TypeError, ValidationError):
            rejected += 1
            continue
        changed = changed or candidate != result
        result = candidate
    if changed:
        result['revision'] = result.get('revision', 0) + 1
        result.pop('draft_id', None)
    return result, rejected


STAGES = ('contact', 'target_role', 'education', 'experience', 'project', 'skills', 'involvement', 'summary')
TITLES = dict(contact='Thông tin cá nhân', target_role='Vị trí mục tiêu', education='Học vấn', experience='Kinh nghiệm', project='Dự án', skills='Kỹ năng', involvement='Hoạt động', summary='Giới thiệu bản thân')
REQUIRED = {
    'education': [('institution', 'tên trường / cơ sở đào tạo'), ('major', 'ngành học hoặc chương trình đào tạo')],
    'experience': [('company', 'tên công ty / nơi làm việc'), ('job_title', 'vị trí công việc'), ('work', 'công việc bạn trực tiếp thực hiện')],
    'project': [('project_name', 'tên dự án / đồ án'), ('role', 'vai trò của bạn trong dự án'), ('work', 'những việc bạn trực tiếp thực hiện trong dự án')],
    'skills': [('items', 'các kỹ năng hoặc công cụ bạn sử dụng được')],
    'involvement': [('activity_name', 'tên hoạt động'), ('role', 'vai trò của bạn'), ('work', 'những việc bạn tham gia thực hiện')],
}
INTRO = {
    'education': 'Tiếp theo là học vấn. Bạn cho mình biết trường / cơ sở đào tạo và ngành học nhé. Có thể thêm thời gian học, bằng cấp, điểm số nếu muốn.',
    'experience': 'Đến phần kinh nghiệm: bạn từng làm ở đâu, vị trí gì và trực tiếp làm những việc nào? Có thể thêm thời gian làm việc. Nếu chưa có kinh nghiệm, cứ nhắn “chưa có”.',
    'project': 'Tiếp theo là dự án / đồ án. Bạn kể tên dự án, vai trò và những việc mình trực tiếp thực hiện nhé. Có thể kèm công nghệ đã dùng và link GitHub của dự án nếu có. Nếu chưa có dự án, nhắn “chưa có”.',
    'skills': 'Đến phần kỹ năng. Bạn dùng được những kỹ năng, công cụ hoặc ngoại ngữ nào? Chỉ cần kể những gì bạn thực sự biết; nếu chưa muốn thêm, nhắn “bỏ qua”.',
    'involvement': 'Bạn có hoạt động ngoại khóa, tình nguyện hay câu lạc bộ nào muốn đưa vào CV không? Nếu có, kể tên hoạt động, vai trò và việc bạn đã làm. Nếu chưa có, nhắn “chưa có”.',
    'summary': 'Cuối cùng, bạn có muốn thêm vài câu giới thiệu bản thân hoặc định hướng nghề nghiệp không? Bạn có thể viết ý thô để tinh chỉnh sau, hoặc nhắn “bỏ qua”.',
}


def remaining_fields(intake):
    profile = intake['profile']
    contact = profile['contact']
    skipped = intake.get('skipped', [])
    fields = []
    if not (contact.get('full_name') or '').strip(): fields.append('contact.full_name')
    email = contact.get('email') or ''
    phone = contact.get('phone') or ''
    valid_email = bool(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email))
    valid_phone = bool(re.fullmatch(r'[+\d\s().-]+', phone)) and 8 <= len(re.sub(r'\D', '', phone)) <= 15
    if not (valid_email or valid_phone): fields.append('contact.reach')
    if not intake.get('target_role') and 'target_role' not in skipped: fields.append('target_role')
    for section in STAGES[2:-1]:
        if section in skipped: continue
        entries = profile[section]
        if not entries:
            fields.append(section)
            continue
        for index, entry in enumerate(entries):
            for field, _ in REQUIRED[section]:
                path = f'{section}.{index}.{field}'
                if path in skipped: continue
                if field == 'work':
                    present = any(entry.get(key) for key in ('description','responsibilities','technologies'))
                elif section == 'experience' and field == 'job_title': present = entry.get('job_title') or entry.get('role')
                elif section == 'education' and field == 'major': present = entry.get('major') or entry.get('field_of_study') or entry.get('degree')
                elif section == 'involvement' and field == 'activity_name': present = entry.get('activity_name') or entry.get('organization')
                else: present = entry.get(field)
                if not present: fields.append(path)
        if intake.get('list_collection_version', 1) >= 2 and section in LISTS and not any(p.startswith(section + '.') for p in fields):
            if intake.get(section + '_next_index') == len(entries):
                fields.append(f'{section}.{len(entries)}.{LISTS[section][1]}')
            elif intake.get(section + '_confirmed_count', 0) != len(entries):
                fields.append(section + '.more')
        if section == 'skills' and not any(p.startswith('skills.') for p in fields):
            fields.extend(language_missing(intake))
        if section == 'project' and not any(p.startswith('project.') for p in fields):
            if intake.get('project_next_index') == len(entries):
                fields.append(f'project.{len(entries)}.project_name')
            elif intake.get('project_confirmed_count', 0) != len(entries):
                fields.append('project.more')
    if not profile.get('summary') and 'summary' not in skipped: fields.append('summary')
    return fields


def missing_fields(intake):
    fields = remaining_fields(intake)
    focus = intake.get('focus_section')
    if focus in STAGES:
        selected = [path for path in fields if path.split('.')[0] == focus]
        return (selected or [focus + '.review']) + [path for path in fields if path.split('.')[0] != focus]
    return fields


def stage_history(intake, messages=None):
    if intake.get('step_history'): return list(intake['step_history'][-24:])
    stages = []
    for message in messages or []:
        data = (message.get('result') or {}).get('intake') or {}
        stage = data.get('step') or (data.get('missing') or [''])[0].split('.')[0]
        if stage in STAGES and (not stages or stage != stages[-1]): stages.append(stage)
    return stages[-24:]


def navigation_signal(intake, text, messages=None):
    from backend.app.schemas.assistant import IntakeSignal
    if not intake: return None
    plain = ''.join(c for c in unicodedata.normalize('NFD', normalized(text)) if not unicodedata.combining(c)).replace('đ','d').strip(' .!?…')
    plain = re.sub(r'^(?:(?:vay|the|bay gio|gio)\s+)?(?:(?:toi|minh|em) (?:muon|can) |cho (?:toi|minh|em) )?', '', plain)
    names = {'du an':'project','do an':'project','hoc van':'education','kinh nghiem':'experience','ky nang':'skills','hoat dong':'involvement','thong tin ca nhan':'contact','lien he':'contact','vi tri muc tieu':'target_role','tom tat':'summary','gioi thieu':'summary'}
    match = re.fullmatch(r'(?:quay lai|tro lai|ve lai|mo lai|bo sung|chinh sua|sua) (?:ve |phan |muc )*('+'|'.join(names)+r')(?: di)?(?:,? (?:toi|minh|em) (?:can|muon) (?:bo sung|sua|chinh sua)(?: them)?)?(?: nhe| nha| a)?', plain)
    if match: return IntakeSignal(kind='navigate',section=names[match[1]],evidence=text)
    if re.fullmatch(r'(?:quay lai|tro lai|ve lai) (?:luc nay|phan truoc|muc truoc|buoc truoc|cau hoi truoc|phan vua roi)(?: di| nhe| nha| a)?', plain):
        current = (missing_fields(intake) or ['complete'])[0].split('.')[0]
        previous = next((stage for stage in reversed(stage_history(intake,messages)) if stage != current),None)
        if previous: return IntakeSignal(kind='navigate',section=previous,evidence=text)
    if intake.get('focus_section') and plain in {'xong','da xong','tiep tuc','giu nguyen','khong sua nua','lam tiep'}:
        return IntakeSignal(kind='resume',section=intake['focus_section'],evidence=text)
    return None


def skip_answer(text):
    value = normalized(text).strip(' .!?…')
    value = re.sub(r'^(?:mình|tôi|em|hiện tại mình|hiện tại tôi)\s+', '', value)
    value = re.sub(r'\s+(?:ạ|nhé|nha|đâu|gì cả|gì)$', '', value)
    return value in {'chưa có','không có','chưa có kinh nghiệm','không có kinh nghiệm','chưa có kinh nghiệm làm việc','không có kinh nghiệm làm việc','chưa có phần này','bỏ qua phần này','chưa có dự án','chưa có hoạt động','chưa có học vấn','chưa có kỹ năng','chưa tham gia hoạt động','bỏ qua','bo qua','skip','chưa biết','không nhớ','chưa muốn cung cấp','không muốn thêm','để sau','không cần','không cần bổ sung','không bổ sung','không thêm nữa','chuyển phần tiếp theo','sang phần tiếp theo'}


def asks_for_explanation(text):
    if clarification_request(text): return True
    plain = ''.join(c for c in unicodedata.normalize('NFD', normalized(text)) if not unicodedata.combining(c)).replace('đ','d')
    plain = plain.strip(' .!?…')
    plain = re.sub(r'^(?:(?:minh|toi|em|to)\s+)?', '', plain)
    plain = re.sub(r'(?:\s+(?:a|nhe|nha|vay|nhi|lam))+$', '', plain)
    return bool(re.fullmatch(r'(?:la sao|sao co|nghia la sao|y (?:ban|la) (?:la )?(?:gi|sao)|chua hieu(?: cau hoi| y ban)?|khong hieu(?: cau hoi| y ban)?|chua biet|giai thich(?: lai| them| ro hon)?(?: giup (?:minh|toi|em))?(?: duoc khong)?|ban dang hoi gi|(?:du an|do an|vai tro|ky nang) la gi)', plain))


EXPLANATIONS = {
    'contact': 'Đây là thông tin để nhà tuyển dụng biết bạn là ai và liên hệ với bạn: họ tên, email hoặc số điện thoại. Bạn chỉ cần gửi thông tin muốn hiển thị trên CV, không cần số giấy tờ hay địa chỉ nhà chi tiết.',
    'target_role': 'Vị trí mục tiêu là công việc bạn muốn ứng tuyển, chẳng hạn thực tập Frontend hoặc nhân viên Marketing. Nếu chưa chọn được, bạn có thể nói lĩnh vực mình quan tâm.',
    'education': 'Học vấn là quá trình học của bạn: trường hoặc cơ sở đào tạo và ngành học. Ví dụ minh họa: học Công nghệ thông tin tại một trường đại học. Bạn có thể kể bằng câu bình thường.',
    'experience': 'Kinh nghiệm là những việc bạn đã thực tế làm, kể cả thực tập, việc bán thời gian hoặc freelance. Bạn kể nơi làm, vị trí và công việc mình phụ trách. Nếu chưa từng đi làm, bạn có thể nói đúng điều đó.',
    'project': 'Dự án / đồ án là một sản phẩm hoặc bài tập thực tế bạn từng thực hiện, ở trường, trong nhóm hoặc tự làm; không nhất thiết là dự án đi làm. Ví dụ minh họa: một website bán hàng, bài phân tích dữ liệu hoặc kế hoạch Marketing cho môn học. Mình muốn biết tên / mục tiêu của bài đó, bạn phụ trách việc gì và đã làm được gì. Bạn có thể kể một bài gần đây nhất bằng lời của mình.',
    'skills': 'Kỹ năng là những điều bạn thực sự làm được: công cụ, phần mềm, ngoại ngữ hoặc cách làm việc. Ví dụ minh họa: dùng Excel, lập trình Python hoặc thuyết trình. Chỉ chọn những gì đúng với bạn.',
    'involvement': 'Đây là các hoạt động ngoài học tập / công việc, như câu lạc bộ, tình nguyện hoặc tổ chức sự kiện. Bạn kể hoạt động nào, vai trò và việc mình tham gia làm. Không bắt buộc phải có phần này.',
    'summary': 'Phần giới thiệu là vài câu ngắn về bạn đang học / làm gì, điểm mạnh thực tế và công việc mong muốn. Bạn cứ viết ý thô; câu chữ có thể tinh chỉnh sau.',
}


def explain_entry_reference(intake, path, text):
    stage = path.split('.')[0]
    entries = intake['profile'].get(stage, [])
    if not isinstance(entries,list):
        return '“Mục” là một phần thông tin trong CV, chẳng hạn học vấn hoặc dự án. Hiện mình đang hỏi phần ' + TITLES[stage].lower() + '; bạn không cần tự tạo thêm mục.'
    count = len(entries)
    if not count: return 'Mình đang hỏi về phần ' + TITLES[stage].lower() + '. Hiện bạn chưa nhập thông tin nào trong phần này; không có yêu cầu phải tạo nhiều mục.'
    parts = path.split('.')
    current = int(parts[1]) if len(parts)==3 and parts[1].isdigit() else 0
    requested = re.search(r'\bmuc\s*(?:thu\s*)?(\d+)\b',fold(text))
    index = int(requested[1])-1 if requested else current
    if not 0 <= index < count:
        return f'Hiện bạn có {count} thông tin trong phần {TITLES[stage].lower()}, chưa có mục {index+1}. Mình đang hỏi về {entry_reference(intake["profile"],stage,current)}. Không cần thêm mục mới trừ khi bạn muốn; dữ liệu hiện tại vẫn được giữ nguyên.'
    reference = entry_reference(intake['profile'],stage,index)
    if count == 1:
        noun = {'project':'dự án','experience':'công việc','education':'quá trình học','involvement':'hoạt động','skills':'nhóm kỹ năng'}.get(stage,'thông tin')
        return f'“Mục 1” trong câu trước chỉ có nghĩa là {reference}, tức thông tin đầu tiên bạn đã kể trong phần này. Hiện chỉ có một {noun} đã nhập; bạn không bắt buộc phải thêm {noun} khác hay tạo thêm mục trong CV. Mình sẽ gọi bằng tên cụ thể để bạn dễ theo dõi; các thông tin đã nhập vẫn được giữ nguyên.'
    listing = '; '.join(f'{n+1}: {entry_reference(intake["profile"],stage,n)}' for n in range(min(count,4)))
    return f'Mỗi mục là một thông tin riêng trong phần {TITLES[stage].lower()}. Bạn hiện có {count} mục: {listing}. “Mục {index+1}” là {reference}. Đây chỉ là cách phân biệt những thông tin đã có, không phải yêu cầu thêm thông tin mới; bước nhập hiện tại vẫn được giữ nguyên.'


def explain_question(intake, text='', messages=None):
    missing = missing_fields(intake)
    if missing and missing[0] in {'education.more','experience.more','involvement.more'}:
        return 'Mình đang kiểm tra bạn đã kể hết các mục trong phần này chưa, không yêu cầu bạn phải có thêm. Bạn có thể kể mục khác hoặc nói “hết rồi” để tiếp tục.\n\n' + question(missing[0],intake)
    if missing and missing[0].startswith('skills'):
        detail = skill_question(missing[0],intake)
        if detail:
            prefix = 'Mình ghi nhận bạn chưa có chứng chỉ. Bạn vẫn có thể ghi khả năng ngoại ngữ thực tế trên CV. ' if no_certificate(text) else 'Mình đang làm rõ thông tin ngoại ngữ để ghi vào CV. '
            return prefix + detail
    if missing and missing[0] == 'project.more':
        return 'Mình đang hỏi bạn đã kể hết các dự án muốn đưa vào CV chưa, không phải yêu cầu bổ sung chi tiết cho dự án cũ. Nếu còn, kể tên dự án tiếp theo; nếu đã hết hoặc không muốn thêm, nhắn “hết rồi”. Các dự án đã nhập vẫn được giữ nguyên.'
    followup = resolve_followup(intake,(missing or ['complete'])[0],text,messages)
    if followup: return followup
    if not missing: return 'Bạn đã hoàn tất các phần. Bạn muốn mình giải thích nội dung nào trước khi chọn mẫu CV?'
    path = missing[0]
    stage = path.split('.')[0]
    topic = clarification_topic(text)
    if topic == 'entry': return explain_entry_reference(intake,path,text)
    if topic in {'skills','education','project'}: return EXPLANATIONS[topic]
    if topic == 'role' and not path.endswith(('.role','.job_title')):
        if len(path.split('.')) == 3: path = '.'.join(path.split('.')[:2]) + '.role'
        elif len(intake['profile'].get('project', [])) == 1:
            stage = 'project'; path = 'project.0.role'
        else: path = stage + '.role'
    elif topic == 'work': path = stage + '.work'
    elif topic == 'major': path = 'education.0.major'
    if path.endswith('.role') or path.endswith('.job_title'):
        parts = path.split('.')
        entries = intake['profile'].get(stage, [])
        entry = entries[int(parts[1])] if len(parts) == 3 and int(parts[1]) < len(entries) else {}
        name = entry.get('project_name') or entry.get('activity_name') or entry.get('company')
        context = f'Trong {entry_reference(intake["profile"],stage,int(parts[1]))}, ' if len(parts)==3 and name else ''
        examples = 'thiết kế, lập trình, kiểm thử hoặc chuẩn bị nội dung'
        if stage == 'project':
            topic = normalized(' '.join([str(entry.get('project_name') or ''),*entry.get('description',[]),*entry.get('technologies',[])]))
            if re.search(r'phân tích|dữ liệu|data|trực quan', normalized(str(entry.get('project_name') or ''))):
                examples = 'thu thập và làm sạch dữ liệu, phân tích hoặc trực quan hóa kết quả'
            elif re.search(r'marketing|truyền thông|chiến dịch', normalized(str(entry.get('project_name') or ''))):
                examples = 'nghiên cứu đối tượng, lập kế hoạch hoặc xây dựng nội dung truyền thông'
            elif re.search(r'web|bán hàng|react|frontend|backend',topic):
                examples = 'thiết kế giao diện, lập trình chức năng, xử lý dữ liệu phía máy chủ hoặc kiểm thử website'
            elif re.search(r'dữ liệu|data|phân tích',topic):
                examples = 'thu thập và làm sạch dữ liệu, phân tích hoặc trực quan hóa kết quả'
            elif re.search(r'marketing|truyền thông|chiến dịch',topic):
                examples = 'nghiên cứu đối tượng, lập kế hoạch hoặc xây dựng nội dung truyền thông'
        return context + 'vai trò là phần bạn trực tiếp đảm nhận, không nhất thiết phải có chức danh. Ví dụ minh họa: ' + examples + '. Đây chỉ là các khả năng để bạn dễ hình dung, chưa được đưa vào CV. Nếu tự làm toàn bộ, bạn có thể nói “mình tự thực hiện toàn bộ dự án”; nếu làm nhóm, chỉ kể phần của bạn. Bạn đã trực tiếp đảm nhận phần nào?'

    if path.endswith('.work'):
        return 'Mình muốn biết cụ thể bạn đã tự làm những việc nào trong mục vừa kể. Có thể mô tả 1–3 việc bằng câu đơn giản; chỉ thêm kết quả hoặc số liệu nếu bạn có thông tin thật.'
    if path.endswith('.major'):
        return 'Ngành học là tên ngành / chương trình bạn theo học tại trường vừa kể, chẳng hạn Kế toán hoặc Công nghệ thông tin. Đây chỉ là ví dụ, bạn dùng tên ngành thật của mình nhé.'
    return EXPLANATIONS[stage]


def direct_signal(intake, text, messages=None):
    """Fast, unambiguous replies; mixed statements and questions go to the model."""
    from backend.app.schemas.assistant import IntakeSignal
    if not intake: return None
    project_signal = project_list_signal(intake,(missing_fields(intake) or ['complete'])[0],text)
    if project_signal: return project_signal
    extra_signal = list_signal(intake,(missing_fields(intake) or ['complete'])[0],text)
    if extra_signal: return extra_signal
    skills_signal = skill_signal((missing_fields(intake) or ['complete'])[0],text)
    if skills_signal: return skills_signal
    if intake.get('pending_polish') and normalized(text).strip(' .!') in {'áp dụng cách viết','áp dụng câu gợi ý','dùng bản tinh chỉnh'}:
        return IntakeSignal(kind='accept_polish',section=(missing_fields(intake) or ['summary'])[0].split('.')[0],evidence=text)
    navigation = navigation_signal(intake, text, messages)
    if navigation: return navigation
    missing = missing_fields(intake)
    if re.fullmatch(r'(?:(?:giúp mình|giúp tôi|hãy|bạn) )?(?:viết (?:lại )?bullet|tạo bullet|ai writer|chỉnh bullet)(?: (?:cho |phần )?(?:dự án|kinh nghiệm|hoạt động|học vấn)(?: này| vừa nhập)?)?(?: nhé| đi)?[.!]?',normalized(text)):
        current=(missing or ['project'])[0].split('.')[0]
        section=next((target for name,target in [('dự án','project'),('kinh nghiệm','experience'),('hoạt động','involvement'),('học vấn','education')] if name in normalized(text)),current)
        if section not in {'project','experience','involvement','education'}: section='project'
        return IntakeSignal(kind='write_bullets',section=section,evidence=text)
    if intake.get('pending_role_wording') and suggestion_acceptance(text):
        return IntakeSignal(kind='accept_wording',section='project',evidence=text)
    if wording_request(text,(missing or ['complete'])[0]):
        return IntakeSignal(kind='wording',section='project',evidence=text)
    if not missing: return None
    if (followup_question(text) or asks_for_explanation(text)) and not personal_facts(text):
        return IntakeSignal(kind='explain',section=missing[0].split('.')[0],evidence=text)
    if skip_answer(text):
        section = missing[0].split('.')[0]
        for term, target in [('kinh nghiệm','experience'),('dự án','project'),('hoạt động','involvement'),('học vấn','education'),('kỹ năng','skills')]:
            if term in normalized(text): section = target; break
        kind = 'not_available' if section != missing[0].split('.')[0] else 'skip'
        return IntakeSignal(kind=kind,section=section,evidence=text)
    plain = ''.join(c for c in unicodedata.normalize('NFD', normalized(text)) if not unicodedata.combining(c)).replace('đ','d')
    if '?' in plain or re.search(r'\b(nhung|tuy nhien|nen|lam sao|the nao|viet gi|ghi gi)\b', plain): return None
    plain = plain.strip(' .!…')
    plain = re.sub(r'^(?:(?:hien tai|tu truoc den gio|truoc gio|den gio|that ra|thuc ra)\s+)?(?:(?:minh|toi|em|to)\s+)?', '', plain)
    plain = re.sub(r'\s+(?:a|nhe|nha)$', '', plain)
    patterns = {
        'experience': r'(?:chua(?: tung)?|khong(?: he)?) (?:lam o dau|lam viec o dau|lam tai dau|di lam(?: bao gio)?|lam viec(?: bao gio)?|thuc tap(?: bao gio)?|lam cho cong ty nao(?: ca)?|co kinh nghiem(?: gi)?(?: ca)?)',
        'project': r'(?:chua(?: tung)?|khong) (?:lam du an(?: nao)?(?: ca)?|lam do an(?: nao)?(?: ca)?|co du an(?: nao)?(?: ca)?)',
        'involvement': r'(?:chua(?: tung)?|khong) tham gia (?:cau lac bo|clb|hoat dong|tinh nguyen)(?: nao)?(?: ca)?',
    }
    for section, pattern in patterns.items():
        if re.fullmatch(pattern, plain):
            return IntakeSignal(kind='not_available',section=section,evidence=text)
    return None


def validated_signal(signal, text):
    if not signal or normalized(signal.evidence) not in normalized(text): return None
    if signal.kind == 'write_bullets':
        # Việc tạo câu mới cần một yêu cầu biên tập, không chỉ dữ kiện nghề nghiệp.
        loi_nhan = ''.join(
            ky_tu for ky_tu in unicodedata.normalize('NFD', normalized(text))
            if not unicodedata.combining(ky_tu)
        ).replace('đ', 'd')
        if not re.search(r'\b(?:viet|tao|tinh chinh|chinh sua|viet lai|toi uu)\b.{0,60}\b(?:bullet|cau|mo ta|noi dung|y)\b|\bai writer\b', loi_nhan):
            return None
    return signal


def accepted_signal(intake, signal, text):
    signal = validated_signal(signal, text)
    if not signal: return None
    missing = missing_fields(intake)
    if not missing: return None
    current = missing[0]
    stage = current.split('.')[0]
    if signal.kind in {'explain','navigate','resume','wording','accept_wording','more_entries','section_complete','accept_polish','write_bullets'} or asks_for_explanation(text): return None
    if signal.section == 'contact': return None
    # Unknown details are scoped to the exact current question, never another section.
    if signal.kind == 'unknown':
        return current if signal.section == stage else None
    if signal.section != stage:
        # A named future section can be declined without skipping the current one.
        return signal.section if signal.section in STAGES and signal.kind == 'not_available' else None
    if stage == 'skills' and (current == 'skills.languages' or current.endswith(('.level','.certificate'))): return current
    if signal.kind == 'not_available': return stage
    return current


def question(path, intake):
    section = path.split('.')[0]
    if section in LISTS and path == section + '.more':
        names = {'education':'trường hoặc chương trình đào tạo', 'experience':'công việc, nơi thực tập hoặc việc freelance', 'involvement':'hoạt động hoặc câu lạc bộ'}
        return f'Bạn còn {names[section]} nào muốn đưa vào CV không? Nếu có, kể tiếp nhé; nếu đã đủ, nhắn “hết rồi”. Những mục đã nhập vẫn được giữ nguyên.'

    stage = path.split('.')[0]
    if path == 'contact.full_name': return 'Bắt đầu với thông tin cá nhân nhé. Bạn muốn ghi họ và tên nào trên CV? Bạn có thể gửi kèm email hoặc số điện thoại liên hệ.'
    if path == 'contact.reach': return 'Nhà tuyển dụng cần thông tin liên hệ. Bạn nhập email hoặc số điện thoại hợp lệ nhé.'
    detail = skill_question(path,intake)
    if detail: return detail
    if path == 'target_role': return 'Bạn muốn ứng tuyển vị trí hoặc lĩnh vực nào? Nếu chưa xác định, bạn có thể nhắn “bỏ qua”.'
    if path == 'project.more':
        names = ', '.join(e.get('project_name') or 'dự án chưa đặt tên' for e in intake['profile']['project'])
        return f'Mình đã ghi nhận {len(intake["profile"]["project"])} dự án: {names}. Bạn còn dự án nào muốn đưa vào CV không? Nếu còn, hãy kể tên dự án tiếp theo; nếu đã nhập hết hoặc không muốn thêm, nhắn “hết rồi” hoặc “không thêm nữa” để sang phần kỹ năng.'
    if path.endswith('.review'):
        return f'Bạn muốn bổ sung hoặc sửa điều gì ở phần {TITLES[stage].lower()}? Bạn cứ kể thông tin mới; nếu giữ nguyên, nhắn “xong” để tiếp tục.'
    if path == stage: return INTRO[stage]
    _, index, field = path.split('.')
    if stage == 'project' and int(index) == len(intake['profile']['project']):
        return 'Bạn kể tên dự án tiếp theo muốn đưa vào CV nhé. Có thể gửi kèm vai trò và việc bạn đã thực hiện; các dự án trước vẫn được giữ nguyên.'
    if field == 'work':
        entry = intake['profile'][stage][int(index)]
        name = entry.get('project_name') or entry.get('company') or entry.get('activity_name')
        context = f'Với {entry_reference(intake["profile"],stage,int(index))}, ' if name else ''
        next_step = 'để chuyển sang câu hỏi về các dự án khác bạn muốn thêm.' if stage == 'project' else 'để sang phần tiếp theo.'
        return context + 'bạn kể những việc trực tiếp thực hiện, công cụ/cách làm và đầu ra hoặc kết quả nếu có nhé. Bạn có thể kể ý thô; AI Writer sẽ giúp viết thành bullet. Một ý cụ thể là đủ, không cần số liệu nếu chưa đo lường. Đây là phần tùy chọn: nếu chưa muốn thêm, nhắn “để sau” hoặc “bỏ qua” ' + next_step
    label = dict(REQUIRED[stage])[field]
    reference=entry_reference(intake['profile'],stage,int(index))
    return f'Với {reference}, mình còn thiếu {label}. Bạn bổ sung giúp mình nhé. Nếu chưa biết hoặc chưa muốn thêm chi tiết này, bạn có thể nhắn “bỏ qua”.'


def collect(session, decision, text, task_id, polish_with_model=False, suy_luan=False):
    previous = session.get('cv_intake')
    before = missing_fields(previous or blank_intake())
    fast_signal = None if suy_luan else direct_signal(previous, text, session.get('messages'))
    bound=contextual_answer((previous or blank_intake())['profile'],(before or ['complete'])[0],text) if not suy_luan and not fast_signal else None
    if bound and not decision.updates: decision=bound
    signal = validated_signal(fast_signal or decision.intake_signal, text)
    if signal and signal.kind in {'not_available', 'skip', 'unknown'}:
        co_du_kien = any(
            cap_nhat.section == signal.section
            and cap_nhat.operation != 'remove_entry'
            and cap_nhat.value not in (None, '', [])
            and supported(cap_nhat.value, text)
            for cap_nhat in decision.updates
        )
        if co_du_kien:
            signal = None
    polish_with_model = bool(polish_with_model and signal and signal.kind == 'write_bullets')
    explaining = bool(signal and signal.kind == 'explain' and normalized(signal.evidence) in normalized(text))
    wording = bool(signal and signal.kind=='wording')
    accepting = bool(signal and signal.kind=='accept_wording')
    if signal and signal.kind in {'more_entries','section_complete'}:
        section = signal.section
        count = len((previous or blank_intake())['profile'].get(section, []))
        first_field = 'project_name' if section == 'project' else LISTS.get(section, ('',''))[1]
        awaiting = before and before[0] == f'{section}.{count}.{first_field}' and (previous or {}).get(section + '_next_index') == count
        if not before or (before[0] != section + '.more' and not awaiting): signal = None
    mixed_explanation = explaining and bool(decision.updates) and not fast_signal and personal_facts(text)
    updates = [] if (signal and signal.kind=='write_bullets') or fast_signal or (explaining and not mixed_explanation) or wording or accepting or (signal and signal.kind in {'more_entries','section_complete'}) else decision.updates
    if suy_luan:
        updates = decision.updates
    if mixed_explanation and not suy_luan:
        statements = factual_clauses(text)
        updates = [patch for patch in updates if any(supported(patch.value, clause) for clause in statements)]
    if signal and signal.kind == 'not_available' and normalized(signal.evidence) in normalized(text):
        updates = [patch for patch in updates if patch.section != signal.section]
    if not suy_luan and not signal and decision.intent in {'build_cv','prepare_cv'}:
        updates = enrich_project_updates((previous or blank_intake())['profile'],(before or ['complete'])[0],text,updates)
    intake, rejected = apply_updates(previous, updates, text)
    if previous is None: intake['list_collection_version'] = 2
    polish_applied = 0
    if signal and signal.kind == 'accept_polish':
        for proposal in intake.pop('pending_polish',[]):
            if proposal['section']!='summary' and (proposal['index'] is None or proposal['index'] >= len(intake['profile'][proposal['section']])): continue
            entry = intake['profile'] if proposal['section']=='summary' else intake['profile'][proposal['section']][proposal['index']]
            if entry.get(proposal['field']) == proposal['original']:
                entry[proposal['field']] = proposal['proposed'];polish_applied += 1
        if polish_applied:
            intake['revision'] = intake.get('revision',0)+1
            intake.pop('draft_id',None)
    if any(p.section == 'skills' for p in updates):
        intake['profile']['skills'] = group_skills(intake['profile']['skills'])
    if before and before[0].startswith('skills.') and before[0].endswith('.level') and no_certificate(text):
        certificate_path = before[0].rsplit('.',1)[0] + '.certificate'
        if certificate_path not in intake['skipped']: intake['skipped'].append(certificate_path)
    if signal and signal.section in {'project','education','experience','involvement'} and signal.kind in {'more_entries','section_complete'}:
        section = signal.section
        if signal.kind == 'more_entries':
            intake[section + '_next_index'] = len(intake['profile'][section])
        elif signal.kind == 'section_complete':
            intake[section + '_confirmed_count'] = len(intake['profile'][section])
            intake.pop(section + '_next_index',None)
            if intake.get('focus_section') == section: intake.pop('focus_section',None)
    wording_reply = None
    accepted_wording = False
    if wording:
        if signal.section=='project' and clarification_topic(text) in {None,'role'}:
            wording_reply, proposal = propose_role(intake,text,(before or ['complete'])[0])
        else:
            proposal = None
            wording_reply = decision.reply.strip() or explain_question(intake,text)
        if proposal: intake['pending_role_wording'] = proposal
        else:
            intake.pop('pending_role_wording',None)
            if signal.section=='project' and clarification_topic(text) in {None,'role'} and before and before[0].startswith('project.') and before[0].endswith('.role'):
                wording_reply = explain_question(intake,text)
    elif accepting:
        intake, wording_reply, accepted_wording = confirm_role(intake,text)
    navigating = bool(signal and signal.kind == 'navigate' and normalized(signal.evidence) in normalized(text))
    resuming = bool(signal and signal.kind == 'resume' and normalized(signal.evidence) in normalized(text))
    if navigating:
        intake['focus_section'] = signal.section
        intake['skipped'] = [path for path in intake.get('skipped',[]) if path.split('.')[0] != signal.section]
        intake['revision'] = intake.get('revision',0) + 1
        intake.pop('draft_id',None)
    focus = intake.get('focus_section')
    if focus and not navigating and (resuming or accepted_wording or any(patch.section == focus for patch in updates)):
        if not any(path.split('.')[0] == focus for path in remaining_fields(intake)):
            intake.pop('focus_section',None)
    missing = missing_fields(intake)
    skipped_now = False
    path = accepted_signal(previous or blank_intake(), signal, text)
    if path and before:
        intake.setdefault('skipped', [])
        if path not in intake['skipped']: intake['skipped'].append(path)
        intake['revision'] = intake.get('revision', 0) + 1
        intake.pop('draft_id', None)
        skipped_now = True
        if intake.get('focus_section') == path.split('.')[0]: intake.pop('focus_section',None)
        missing = missing_fields(intake)
    history = stage_history(previous or blank_intake(),session.get('messages'))
    for stage in [(before or [''])[0].split('.')[0], (missing or [''])[0].split('.')[0]]:
        if stage in STAGES and (not history or history[-1] != stage): history.append(stage)
    intake['step_history'] = history[-24:]
    intake['current_step'] = missing[0] if missing else 'complete'
    # The intake owns follow-up requests; the model only answers actual questions.
    model_reply = decision.reply.strip() if bound or decision.intent in {'advice', 'clarify'} or '?' in text or asks_for_explanation(text) else ''
    reply = model_reply or 'Mình đã nhận thông tin bạn vừa chia sẻ.'
    if wording_reply:
        reply = wording_reply
    elif navigating:
        reply = f'Mình đã quay lại phần {TITLES[signal.section].lower()}. Những thông tin đã nhập vẫn được giữ nguyên.'
    elif resuming:
        reply = 'Mình sẽ tiếp tục từ thông tin bạn đã cung cấp.'
    elif explaining:
        reply = decision.reply.strip() if mixed_explanation and decision.reply.strip() else explain_question(previous or blank_intake(), text, session.get('messages'))
    elif signal and signal.kind == 'more_entries':
        reply = f'Được nhé, mình sẽ thêm thông tin {TITLES[signal.section].lower()} mới và giữ nguyên các mục đã nhập.'
    elif signal and signal.kind == 'section_complete':
        reply = f'Đã ghi nhận bạn đã kể hết phần {TITLES[signal.section].lower()}. Mình giữ nguyên danh sách hiện tại và chuyển sang phần tiếp theo.'
    elif signal and signal.kind == 'accept_polish':
        reply = f'Đã áp dụng {polish_applied} phần tinh chỉnh bạn vừa duyệt.' if polish_applied else 'Nội dung đã thay đổi, nên mình chưa áp dụng gợi ý cũ. Bạn có thể yêu cầu tinh chỉnh lại.'
    elif not previous: reply = 'Mình sẽ cùng bạn hoàn thiện CV từng phần. Phần nào chưa có, bạn cứ nói “chưa có”; mình sẽ chuyển sang phần tiếp theo.'
    elif skipped_now:
        title = TITLES[path.split('.')[0]].lower()
        if len(path.split('.')) == 3:
            field = path.split('.')[-1]
            detail = 'mô tả công việc/kết quả chi tiết' if field == 'work' else dict(REQUIRED[path.split('.')[0]]).get(field, 'chi tiết này')
            reply = f'Được nhé, mình sẽ chưa thêm {detail}. Các thông tin {title} đã nhập vẫn được giữ nguyên.'
        else:
            reply = f'Mình hiểu rồi, mình sẽ bỏ qua phần {title} và giữ lại những thông tin bạn đã cung cấp.'
    elif updates and any(p.section == 'skills' for p in updates):
        grouped = intake['profile']['skills']
        reply = 'Mình đã ghi nhận và phân nhóm kỹ năng của bạn:\n' + '\n'.join(f'• {e["group"]}: {", ".join(e["items"])}' for e in grouped)
    elif rejected: reply = 'Có chi tiết chưa đối chiếu được với lời bạn kể nên mình chưa đưa vào bản nháp.'
    elif updates and any(p.section == 'project' and p.field == 'project_type' for p in updates):
        project_index = next(p.index for p in updates if p.section == 'project' and p.field == 'project_type')
        entry = intake['profile']['project'][project_index]
        reply = f'Mình đã ghi nhận {entry_reference(intake["profile"],"project",project_index)}; loại dự án: {entry.get("project_type")}. ' + (f'Phần bạn trực tiếp làm: {entry["role"]}. Mình đã có mô tả phần bạn đảm nhận, không cần liệt kê thêm vai trò.' if entry.get('role') else 'Mình sẽ hỏi thêm phần bạn trực tiếp đảm nhận nếu chưa có thông tin.')
    if len(updates) > 1 and not rejected and not wording:
        labels = {'full_name':'họ tên','email':'email','phone':'điện thoại','institution':'trường','major':'ngành học','project_name':'tên dự án','project_type':'loại dự án','job_title':'vị trí','company':'nơi làm việc','description':'công việc','technologies':'công nghệ','github_url':'GitHub','demo_url':'link demo','project_url':'link dự án','items':'kỹ năng'}
        details = []
        for patch in updates:
            value = ', '.join(patch.value) if isinstance(patch.value,list) else patch.value
            if isinstance(value,str): details.append(f'{labels.get(patch.field,patch.field or TITLES[patch.section])}: {value}')
        if details: reply = 'Mình đã ghi nhận:\n' + '\n'.join('• ' + detail for detail in details) + '\n\n' + reply
    side_answer = cv_question_answer(text)
    if side_answer and not wording and (not explaining or mixed_explanation):
        reply += '\n\n' + side_answer
    if missing:
        if not (explaining or wording or (accepting and not accepted_wording)):
            if missing[0] == 'contact.reach' and not updates and not model_reply and not side_answer:
                reply = question(missing[0], intake)
            else:
                reply += '\n\n' + question(missing[0], intake)
    elif not (wording or (accepting and not accepted_wording)):
        reply += '\n\nMình đã đi qua tất cả các phần của CV. Bạn có thể yêu cầu sửa thêm, hoặc mở form kiểm tra thông tin rồi chọn mẫu CV.'
    stage = missing[0].split('.')[0] if missing else None
    frame=dialogue_context(intake,(missing or ['complete'])[0],session.get('messages'))
    if not (explaining or wording):
        intake['dialogue_focus'] = {k:frame[k] for k in ('section','index','field','action','entity','known_role')}
    from backend.app.services.cv.cv_polish import chat_proposals
    suggestions = chat_proposals(previous,intake,updates,use_model=polish_with_model) if updates and not (explaining or wording) else []
    result = dict(type='cv_intake', text=reply, intake=dict(profile=intake['profile'],target_role=intake.get('target_role'),missing=missing,revision=intake.get('revision',0),step=stage,step_title=TITLES.get(stage,'Hoàn tất'),step_number=STAGES.index(stage)+1 if stage else len(STAGES),total_steps=len(STAGES)), _intake=intake)
    if signal and signal.kind=='write_bullets':
        from backend.app.services.cv.cv_writer import WriterRequest,write_bullets,preserve_unedited_lines
        entries=intake['profile'][signal.section]
        if entries:
            frame=intake.get('dialogue_focus') or {}
            index=frame.get('index') if frame.get('section')==signal.section and frame.get('index') is not None else len(entries)-1
            index=min(index,len(entries)-1)
            entry=entries[index]
            field='details' if signal.section=='education' else 'description'
            original=entry.get(field) or []
            generated=write_bullets(WriterRequest(section=signal.section,field=field,entry=entry,text='\n'.join(original)),use_model=polish_with_model)
            if generated['bullets']:
                merged=preserve_unedited_lines(original,generated['bullets'])
                suggestions=[dict(section=signal.section,index=index,field=field,original=entry.get(field,[]),proposed=[b['text'] for b in merged],bullet_sources=[b['sources'] for b in merged],questions=generated['questions'])]
                result['text']='Mình đã viết lại các ý bạn cung cấp thành bullet. Bạn kiểm tra câu đề xuất và thông tin nguồn rồi chọn áp dụng; dữ kiện gốc vẫn được giữ nguyên.'
            else:
                result['text']='Để viết bullet đúng với bạn, mình cần biết việc bạn trực tiếp thực hiện. '+ ' '.join(generated['questions'])
        else:
            result['text']='Bạn muốn viết bullet cho mục nào? Kể tên công việc/dự án và những việc bạn trực tiếp thực hiện; mình sẽ viết từ các thông tin đó.'
    if suggestions: intake['pending_polish'] = suggestions
    if suggestions: result['wording_suggestions'] = suggestions
    if not missing:
        draft_id = 'draft_' + task_id.removeprefix('task_')
        intake['draft_id'] = draft_id
        result.update(href=f'/workspace/resumes/new?draft={draft_id}',
            _profile_draft=dict(draft_id=draft_id,base_profile_id=None,version=1,status='editing',profile=intake['profile'],updated_at=utc_now(),confirmed_profile_id=None,confirmation_event_id=None))
    if suy_luan:
        result['text'] = tao_phan_hoi(
            session, text, intake, missing, decision,
            result['text'], result.get('wording_suggestions', []), rejected,
        )
    return result


def fold(text):
    return ''.join(c for c in unicodedata.normalize('NFD', text.casefold()) if not unicodedata.combining(c)).replace('đ', 'd')


def clarification_topic(text):
    plain = fold(text)
    if re.search(r'\bmuc\s*(?:thu\s*)?\d+\b|\bmuc (?:la (?:gi|sao|soa)|nghia la)|\b(?:co nhieu|bao nhieu) muc\b',plain): return 'entry'
    for pattern, topic in [(r'\b(vai tro|chuc danh|trach nhiem)\b','role'),(r'\b(ky nang|cong cu)\b','skills'),(r'\b(nganh hoc|chuyen nganh)\b','major'),(r'\b(hoc van)\b','education'),(r'\b(cong viec|nhiem vu)\b','work'),(r'\b(du an|do an)\b','project')]:
        if re.search(pattern,plain): return topic
    return None


def clarification_request(text):
    """Recognize questions about how to answer, even without a question mark."""
    plain = fold(' '.join(text.split()))
    # A message containing a personal fact plus a question needs semantic extraction.
    if re.search(r'\b(?:minh|toi|em|to) (?:da |dang |se |chi )?(?:lam|phu trach|dam nhan|xay dung|thiet ke|hoc|biet|su dung)\b',plain):
        return False
    query = bool(re.search(r'\b(?:nhung gi|la gi|la sao|la soa|co nhieu muc|bao nhieu muc|gom gi|nghia la|nhu the nao|ra sao|can ghi gi|nen ghi gi|phai viet gi|viet the nao|ghi the nao|giai thich|cho (?:minh |em |toi )?vi du)\b',plain))
    subject = bool(re.search(r'\b(?:vai tro|trach nhiem|cong viec|du an|do an|ky nang|hoc van|nganh hoc|muc(?:\s*(?:thu\s*)?\d+)?|muc nay|muc do|phan nay|phan do|cau hoi)\b',plain))
    return query and (subject or bool(re.search(r'\b(?:giai thich|vi du|can ghi gi|nen ghi gi|phai viet gi)\b',plain)))


def answer_context(profile, path):
    parts = path.split('.')
    if path in {'education.more','experience.more','involvement.more'}:
        section=path.split('.')[0]
        return dict(section=section,index=len(profile[section]),asked_field='more',instruction='Hỏi còn mục nào muốn thêm hay đã hết. Kể ngay mục tiếp theo thì ghi vào index này, không sửa mục cũ. Chỉ section_complete khi người dùng xác nhận đã hết; câu hỏi thì explain.')
    if path == 'project.more':
        return dict(section='project',index=len(profile['project']),asked_field='more',instruction='Hỏi còn dự án nào muốn thêm hay đã hết. Nếu kể dự án tiếp theo, thêm tại index này; không ghi đè dự án cũ. Nếu chưa hiểu thì explain, nếu đã hết thì section_complete, nếu còn nhưng chưa kể thì more_entries. Chỉ hoàn tất danh sách khi người dùng xác nhận.')
    if len(parts) != 3 or not parts[1].isdigit(): return None
    section, index, field = parts[0], int(parts[1]), parts[2]
    entries = profile.get(section, [])
    if index >= len(entries): return None
    return dict(section=section,index=index,asked_field=field,
                data_field='description' if field == 'work' else field,
                entry=entries[index],
                instruction='Hiểu câu ngắn theo đúng mục này. Chép nguyên văn dữ kiện; vai trò không bắt buộc là chức danh. Nếu mơ hồ, hỏi cụ thể điều chưa rõ, không lặp lại câu hỏi đã được trả lời.')


def entry_reference(profile, section, index):
    labels = {'project':'dự án','education':'học vấn','experience':'kinh nghiệm','involvement':'hoạt động','skills':'nhóm kỹ năng'}
    entries = profile.get(section, [])
    entry = entries[index] if isinstance(entries,list) and index < len(entries) else {}
    name = next((entry.get(key) for key in ('project_name','institution','company','activity_name','organization','group') if entry.get(key)),None)
    label = labels.get(section,'thông tin')
    if name: return f'{label} “{name}”'
    return label + (f' thứ {index+1}' if len(entries)>1 else ' của bạn')


def contextual_answer(profile, path, text):
    if wording_request(text,path): return None
    if clarification_request(text): return None
    if path == 'project' or path == 'project.more' or re.fullmatch(r'project\.\d+\.project_name',path):
        extracted = enrich_project_updates(profile,path,text,[])
        if {'project_name','project_type','role','description'} <= {p.field for p in extracted}:
            return IntentDecision(intent='build_cv',updates=extracted)
    if path.startswith('skills'):
        return skill_answer(profile,path,text)
    context = answer_context(profile, path)
    if not context or path == 'project.more' or context['section'] not in {'project','experience','involvement'}: return None
    plain = fold(' '.join(text.split())).strip(' .!…')
    field = context['asked_field']
    personal = re.search(r'dự án cá nhân|du an ca nhan',text,re.I)
    owns_all = bool(re.search(r'\b(?:minh|toi|em|to) (?:tu )?(?:lam het|lam toan bo|thuc hien toan bo|tu lam)\b',plain))
    if context['section']=='project' and personal and owns_all and field in {'role','work'} and not re.search(r'\b(?:bang|su dung|cong nghe|cong cu)\b',plain) and not re.search(r'[?]|\b(?:vi du|gia su|neu|nhung|khong|chua)\b',plain):
        updates=[]
        if not context['entry'].get('project_type'):
            updates.append(ProfilePatch(section='project',index=context['index'],field='project_type',value=personal.group(),evidence=text))
        if field=='role':
            updates.append(ProfilePatch(section='project',index=context['index'],field='role',value=text.strip(),evidence=text))
        return IntentDecision(intent='build_cv',reply='Mình hiểu đây là dự án cá nhân và bạn tự thực hiện toàn bộ, nên không cần liệt kê thêm vai trò. Mô tả công việc hoặc kết quả bên dưới là phần bổ sung tùy chọn.',updates=updates)
    if len(text) > 180 or re.search(r'\b(?:bang|su dung|dong thoi|kiem)\b', plain) or re.search(r'[,?;:\n]|\b(nhung|vi du|la sao|chua|khong|nen|hay la|duoc ko|duoc khong|the nao|lam sao|quay lai|bo qua)\b', plain): return None
    # Only direct self-attribution; a teammate's or the group's work is not the user's role.
    statement = bool(re.fullmatch(
        r'(?:(?:minh|toi|em|to) (?:chi )?)?(?:'
        r'lam (?:het|tat ca|toan bo|ca|chinh|phan|giao dien|backend|frontend|thiet ke|lap trinh)\b.*|'
        r'(?:tu lam|tu thuc hien|tu trien khai|phu trach|dam nhan|ho tro|chiu trach nhiem)\b.*)', plain))
    role_label = plain in {'frontend','backend','fullstack','full-stack','thanh vien','truong nhom','lap trinh vien','thiet ke giao dien'}
    if not (statement or role_label): return None
    field = context['asked_field']
    if field == 'work' and re.search(r'\b(het|tat ca|toan bo|moi thu|tu lam)\b', plain):
        return IntentDecision(intent='build_cv',reply='Mình hiểu bạn phụ trách toàn bộ. Để đưa vào CV rõ ràng, mình cần vài việc cụ thể bạn đã thực hiện; mình sẽ không tự đoán các công việc đó.')
    if field not in {'role','job_title'}: return None
    return IntentDecision(intent='build_cv',
        reply=f'Mình đã ghi nhận vai trò bạn vừa mô tả: “{text.strip()}”.',
        updates=[ProfilePatch(section=context['section'],index=context['index'],field='role',value=text.strip(),evidence=text)])


class PhanHoi(StrictModel):
    reply: str = Field(min_length=1, max_length=1800)


def tao_phan_hoi(phien, tin_nhan, ban_nhap, con_thieu, quyet_dinh,
                 du_phong, goi_y, bi_loai):
    """Generate dialogue from validated state without allowing another data update."""
    from ai.prompts.assistant_prompt import DOI_THOAI
    ngu_canh = {
        'message': tin_nhan,
        'profile': ban_nhap['profile'],
        'current_step': ban_nhap.get('current_step'),
        'missing_fields': con_thieu,
        'skipped': ban_nhap.get('skipped', []),
        'signal': quyet_dinh.intake_signal.model_dump() if quyet_dinh.intake_signal else None,
        'proposed_updates': [cap_nhat.model_dump() for cap_nhat in quyet_dinh.updates],
        'rejected_updates': bool(bi_loai),
        'wording_suggestions': goi_y,
        'draft_ready': bool(ban_nhap.get('draft_id')),
        'earlier_reply': quyet_dinh.reply,
    }
    lich_su = [
        {'role': luot['role'], 'content': luot.get('text', '')[:900]}
        for luot in phien.get('messages', [])[-6:]
        if luot.get('role') in {'user', 'assistant'} and luot.get('text')
    ]
    try:
        with llm_deadline(35):
            phan_hoi = request_structured([
                {'role': 'system', 'content': DOI_THOAI},
                *lich_su,
                {'role': 'user', 'content': json.dumps(ngu_canh, ensure_ascii=False)},
            ], PhanHoi, task='assistant')
        return phan_hoi.reply.strip() or du_phong
    except OllamaError:
        return du_phong


def dialogue_context(intake, path, messages=None):
    parts = path.split('.')
    section = parts[0]
    index = int(parts[1]) if len(parts)==3 and parts[1].isdigit() else None
    entries = intake['profile'].get(section, [])
    entry = entries[index] if isinstance(entries,list) and index is not None and index < len(entries) else None
    field = parts[-1] if len(parts) > 1 else None
    action = 'add_optional_detail_to_existing_entry' if field=='work' else ('review_existing_entry' if field=='review' else 'fill_current_field')
    last = next((m for m in reversed(messages or []) if m.get('role')=='assistant'),None)
    previous = intake.get('dialogue_focus') or {}
    return dict(section=section,index=index,field=field,action=action,
                entity=entry_reference(intake['profile'],section,index) if entry is not None else None,
                known_role=(entry or {}).get('role'),
                previous_request=previous,
                last_assistant_message=(last or {}).get('text','')[:1400],
                recent_user_messages=[m.get('text','')[:600] for m in (messages or []) if m.get('role')=='user'][-4:],
                rule='Các câu hỏi lại về thêm/sửa/cái đó phải gắn với yêu cầu và đối tượng vừa nói. Bổ sung mô tả cho một dự án đã có KHÔNG phải yêu cầu thêm dự án khác. Không dùng câu hỏi làm dữ kiện CV.')


def followup_question(text):
    plain = fold(' '.join(text.split())).strip(' .!?…')
    asks = bool(re.search(r'\b(?:nghia la|y la|co phai|phai khong|dung khong)\b|\b(?:a|ha|nhi|vay)$|[?]',fold(text)))
    # A request to create another entry is different from checking what we meant.
    if re.search(r'\b(?:minh|toi|em|to) (?:muon|dinh|se|co the)\b',plain) and not re.search(r'\b(?:nghia la|y la|co phai)\b',plain):
        return False
    extra = bool(re.search(r'\b(?:them|bo sung|lam them|tao them)\b.{0,45}\b(?:du an|do an|muc|cai|cong viec)\b.{0,25}\b(?:khac|moi|nua)\b',plain))
    old = bool(re.search(r'\b(?:y la|nghia la|co phai)\b.{0,45}\b(?:cai cu|du an cu|du an do|vua ke|dang co)\b',plain))
    location = bool(re.search(r'\b(?:cau|goi y|cach viet) (?:do|nay)\b.{0,40}\b(?:o dau|cho nao|muc nao)\b',plain))
    return (asks and (extra or old)) or location


def resolve_followup(intake, path, text, messages=None):
    if not followup_question(text): return None
    frame = dialogue_context(intake,path,messages)
    proposal = intake.get('pending_role_wording')
    plain = fold(text)
    if proposal and re.search(r'\b(?:cau|goi y|cach viet) (?:do|nay)\b',plain):
        index=proposal['index']
        return f'Câu gợi ý “{proposal["value"]}” dùng cho ô Vai trò của {entry_reference(intake["profile"],"project",index)}, không phải một dự án mới. Câu này chưa được áp dụng; nếu thấy đúng, bạn có thể nhắn “dùng câu này”.'
    if frame['entity'] and frame['action']=='add_optional_detail_to_existing_entry':
        role = ' Phạm vi bạn đảm nhận đã được ghi nhận rồi.' if frame['known_role'] else ''
        return f'Không phải thêm dự án khác nhé. Mình đang nói tiếp về {frame["entity"]} bạn đã kể.{role} Câu vừa rồi chỉ hỏi bạn có muốn bổ sung một việc hoặc kết quả cho chính thông tin đó để CV rõ hơn không. Đây là tùy chọn; nếu chưa muốn bổ sung, nhắn “để sau”. Dự án hiện tại vẫn được giữ nguyên.'
    if frame['entity']:
        return f'Mình vẫn đang hỏi về {frame["entity"]} đã có, không yêu cầu tạo dự án hay mục mới. Bạn có thể bổ sung hoặc làm rõ thông tin cho chính mục này; các dữ kiện đã nhập không thay đổi.'
    if frame['section']=='project' and not intake['profile']['project']:
        return 'Mình đang hỏi dự án đầu tiên bạn muốn đưa vào CV, không yêu cầu phải có nhiều dự án. Bạn có thể kể một dự án cá nhân hoặc đồ án ở trường; nếu chưa có, cứ nói “chưa có”.'
    focus = intake.get('dialogue_focus') or {}
    if focus.get('entity'):
        return f'Câu trước vẫn nói về {focus["entity"]}, không yêu cầu thêm dự án khác. Hiện bạn có thể tiếp tục phần đang nhập hoặc nói rõ muốn quay lại bổ sung mục nào; thông tin cũ vẫn được giữ nguyên.'
    return 'Bạn đang hỏi có cần thêm một dự án khác hay chỉ bổ sung thông tin cho dự án đã kể? Mình chưa thêm hoặc thay đổi mục nào; bạn nhắc tên dự án để mình giải thích đúng ý nhé.'


LISTS = {'education': ('học vấn', 'institution'), 'experience': ('kinh nghiệm', 'company'), 'involvement': ('hoạt động', 'activity_name')}


def list_signal(intake, path, text):
    section = path.split('.')[0]
    if section not in LISTS: return None
    count = len(intake['profile'][section])
    awaiting = path == f'{section}.{count}.{LISTS[section][1]}' and intake.get(section + '_next_index') == count
    if path != section + '.more' and not awaiting: return None
    plain = fold(' '.join(text.split())).strip(' .!…')
    plain = re.sub(r'^(?:minh|toi|em) ', '', plain)
    plain = re.sub(r' (?:nhe|nha|a)$', '', plain)
    if plain in {'khong','khong con','het roi','het','da het','da nhap het','xong','da xong','chi co vay','khong them nua','bo qua','de sau','chua co','khong co them'} or re.fullmatch(r'(?:khong con|khong co) (?:kinh nghiem|cong viec|hoat dong|chuong trinh|truong)(?: nao)?(?: khac| nua)?',plain):
        return IntakeSignal(kind='section_complete', section=section, evidence=text)
    if plain in {'co','con','van con','con nua','co them','chua het','con mot cai nua','them nua'} or re.fullmatch(r'(?:con|co them|muon them) (?:kinh nghiem|cong viec|hoat dong|chuong trinh|truong)(?: khac| nua)?',plain):
        return IntakeSignal(kind='more_entries', section=section, evidence=text)
    return None


def personal_facts(text):
    """Mixed fact + question must reach extraction, not the explain-only shortcut."""
    clauses = re.split(r'[,;.!?\n]|\bnhung\b', fold(text))
    return any(re.match(r'\s*(?:minh|toi|em|to) (?:da |dang |tung |chi )?(?:hoc|lam|phu trach|su dung|biet|tham gia|tot nghiep|thuc tap|co du an)\b', clause) and not re.search(r'\b(?:vi du|gia su|hay|la sao|la gi|nen|phai khong)\b',clause) for clause in clauses)


def factual_clauses(text):
    return [clause.strip() for clause in re.split(r'[,;.!?\n]',text) if clause.strip() and not re.search(r'\b(?:vi du|gia su|la sao|la gi|nen ghi|phai viet|thi sao)\b|^\s*(?:neu|ban muon|co phai)\b', fold(clause))]


def upgrade_lists(intake):
    """Resume old sessions without re-asking completed earlier sections."""
    from copy import deepcopy
    if not intake or intake.get('list_collection_version',1)>=2: return intake
    result=deepcopy(intake)
    current=(missing_fields(intake) or ['summary'])[0].split('.')[0]
    position=STAGES.index(current) if current in STAGES else len(STAGES)
    for section in LISTS:
        if STAGES.index(section)<position:
            result[section+'_confirmed_count']=len(result['profile'][section])
    result['list_collection_version']=2
    return result


def cv_question_answer(text):
    plain=fold(text)
    if not re.search(r'[?]|\b(?:bat buoc|can khong|duoc khong|phai co|thi sao|nen ghi gi)\b',plain): return None
    if re.search(r'\b(?:ket qua|so lieu|thanh tich)\b',plain):
        return 'Không bắt buộc có số liệu hoặc thành tích định lượng. Bạn có thể nêu đầu ra thực tế như tính năng đã hoàn thành, sản phẩm hoặc việc đã bàn giao; nếu chưa có thì để trống. Mình sẽ không tự đặt số liệu hoặc kết quả cho bạn.'
    if re.search(r'\b(?:chung chi|ielts|toeic)\b',plain):
        return 'Không bắt buộc có chứng chỉ để ghi ngoại ngữ. Bạn có thể nêu ngôn ngữ và khả năng sử dụng thực tế; chỉ ghi tên chứng chỉ hoặc điểm khi bạn đã có kết quả thật.'
    if re.search(r'\b(?:gpa|diem trung binh)\b',plain):
        return 'GPA là phần tùy chọn. Bạn có thể để trống; nếu ghi thì dùng điểm thực tế và thang điểm của trường.'
    return None


def project_list_signal(intake, path, text):
    awaiting = intake.get('project_next_index') == len(intake['profile']['project']) and path == f"project.{len(intake['profile']['project'])}.project_name"
    if path != 'project.more' and not awaiting:
        return None
    plain = fold(' '.join(text.split())).strip(' .!…')
    plain = re.sub(r'^(?:(?:minh|toi|em) )?', '', plain)
    plain = re.sub(r' (?:nhe|nha|a)$', '', plain)
    done = {'chua co', 'khong', 'khong con', 'khong co', 'khong con du an nao', 'khong co du an nao khac',
            'het roi', 'het', 'da het', 'da nhap het', 'xong', 'da xong', 'chi co du an nay',
            'chi co mot du an', 'khong them nua', 'khong muon them', 'bo qua', 'de sau'}
    more = {'co', 'con', 'co con', 'van con', 'con nua', 'co them', 'them du an', 'them du an khac',
            'muon them du an', 'con du an khac', 'con mot du an nua', 'chua het'}
    if plain in done:
        return IntakeSignal(kind='section_complete',section='project',evidence=text)
    if plain in more:
        return IntakeSignal(kind='more_entries',section='project',evidence=text)
    return None


def explicit_project(text, intake):
    from backend.app.services.conversation.assistant_routing import source_evidence
    from backend.app.schemas.assistant import IntentDecision
    path = (missing_fields(intake) or ['complete'])[0]
    if (path != 'project' and not path.startswith('project.')) or re.search(r'[?]|\b(?:neu|gia su|vi du|khong phai|chua lam|khong lam|hay tao|hay viet)\b',fold(text)):
        return None
    match = re.fullmatch(r'\s*(?:Dự án|Project)\s+([^:\n?]{2,240})\s*[:：]\s*(?:với\s+)?(?:công việc|nhiệm vụ|mô tả)\s*:?\s*(.{20,})',text,re.I|re.S)
    if not match or len(re.findall(r'(?:^|[\n.;])\s*(?:Dự án|Project)\s+',text,re.I)) > 1:
        return None
    name, work = match[1].strip(), match[2].strip()
    entries = intake['profile']['project']
    found = [i for i,e in enumerate(entries) if fold(e.get('project_name') or '')==fold(name)]
    if len(found)>1: return None
    index = found[0] if found else len(entries)
    parts = path.split('.')
    if not found and len(parts)==3 and parts[1].isdigit() and int(parts[1])<len(entries):
        index = int(parts[1])
        if entries[index].get('project_name'): return None
    if index>30: return None
    # Sentence boundaries keep decimal commas, percent ranges and parentheses intact.
    sentences = [part.strip() for part in re.split(r'(?<=[.!])\s+(?=[A-ZĐÀ-Ỹ])|,\s*(?=Đạt\b)',work) if part.strip()]
    if len(sentences)>20: return None
    updates = [ProfilePatch(section='project',index=index,field='project_name',value=name,
                            evidence=source_evidence(name,text))]
    updates.extend(ProfilePatch(section='project',index=index,field='description',operation='append',
                                value=[part],evidence=source_evidence(part,text)) for part in sentences)
    return IntentDecision(intent='build_cv',updates=updates)


def enrich_project_updates(profile, path, text, updates):
    result = list(updates)
    if not path.startswith('project'):
        return result
    # Supplement only affirmative first-person statements, never examples or questions.
    plain = fold(text)
    if re.search(r'[?]|\b(?:neu|gia su|vi du|nhung|khong phai|chua lam|khong lam)\b', plain):
        return result
    personal = re.search(r'\bdự án cá nhân\b', text, re.I)
    own = re.search(r'\b(?:mình|tôi|em)\s+(?:trực tiếp\s+)?(?:làm|xây dựng|phát triển|thiết kế|triển khai|lập trình)\s+[^,;\n.!?]+', text, re.I)
    if not personal or not own:
        return result
    # Ambiguous messages about several projects must be resolved by the model.
    indices = {p.index for p in result if p.section == 'project' and p.index is not None}
    parts = path.split('.')
    if len(indices) > 1:
        return result
    index = next(iter(indices), int(parts[1]) if len(parts)==3 and parts[1].isdigit() else len(profile['project']))
    if index > len(profile['project']):
        return result
    entry = profile['project'][index] if index < len(profile['project']) else {}
    def valid(p):
        return normalized(p.evidence) in normalized(text) and supported(p.value,p.evidence)
    fields = {p.field for p in result if p.section=='project' and p.index==index and valid(p)}
    additions = [('project_type', personal.group())]
    # A stated activity is a role description, not an inferred full-stack/lead title.
    activity = own.group().strip()
    broad = re.search(r'\b(?:het|toan bo|tat ca|moi thu)\b',fold(activity))
    if not entry and 'project_name' not in fields and not broad:
        label = re.sub(r'^(?:mình|tôi|em)\s+(?:trực tiếp\s+)?(?:làm|xây dựng|phát triển|thiết kế|triển khai|lập trình)\s+', '',activity,flags=re.I)
        additions.insert(0,('project_name',label))
    if not entry and 'project_name' not in fields and not any(k=='project_name' for k,v in additions):
        return result
    if not entry.get('role') and 'role' not in fields:
        additions.append(('role',activity))
    if not broad and not any(entry.get(k) or k in fields for k in ('description','work','contributions','outcomes')):
        additions.append(('description',[activity]))
    for field,value in additions:
        evidence = value[0] if isinstance(value,list) else value
        if field not in fields and not entry.get(field) and len(evidence) <= 1500:
            result = [p for p in result if not (p.section=='project' and p.index==index and p.field==field and not valid(p))]
            result.append(ProfilePatch(section='project',index=index,field=field,value=value,evidence=evidence))
    return result


LANGUAGE = re.compile(r'\b(tieng anh|english|tieng nhat|japanese|tieng han|korean|tieng trung|chinese|tieng phap|french|tieng duc|german)\b')
LANGUAGE_LABELS = dict(zip(['tieng anh','english','tieng nhat','japanese','tieng han','korean','tieng trung','chinese','tieng phap','french','tieng duc','german'],['Tiếng Anh','Tiếng Anh','Tiếng Nhật','Tiếng Nhật','Tiếng Hàn','Tiếng Hàn','Tiếng Trung','Tiếng Trung','Tiếng Pháp','Tiếng Pháp','Tiếng Đức','Tiếng Đức']))
CERT = re.compile(r'\b(ielts|toeic|toefl|jlpt|topik|hsk|delf|dalf|goethe|cambridge)\b')
LEVEL = re.compile(r'\b(a[12]|b[12]|c[12]|n[1-5]|co ban|giao tiep|doc hieu|thanh thao|trung cap|so cap|cao cap|luu loat|nghe|noi|doc|viet)\b')
GROUPS = {
    'Ngôn ngữ lập trình': {'python','pyton','javascript','typescript','java','c++','c#','sql','go','rust'},
    'Framework & thư viện': {'pytorch','tensorflow','numpy','pandas','scikit-learn','sklearn','hugging face','huggingface','unsloth','langgraph','langchain','react','fastapi','django','flask','node.js','transformers'},
    'Công cụ phát triển': {'git','docker','google earth engine','gee','qgis','jupyter','jupyter notebook','vs code','visual studio code','google colab','colab','mlflow','cuda','excel','power bi','tableau'},
    'AI & học máy': {'cnn','transformer','rag','prompt engineering','promt engineering','computer vision','machine learning','deep learning'},
    'Kỹ năng làm việc': {'giao tiep','lam viec nhom','thuyet trinh','quan ly thoi gian','giai quyet van de'},
}


def language_key(entry):
    for item in entry.get('items',[]):
        match=LANGUAGE.search(fold(item))
        if match: return match.group()
    return None


def category(item, fallback=None):
    plain=fold(item).strip()
    if LANGUAGE.search(plain): return 'Ngoại ngữ · '+LANGUAGE_LABELS[LANGUAGE.search(plain).group()]
    base = plain.split('(',1)[0].strip()
    for label,words in GROUPS.items():
        if plain in words or base in words: return label
    aliases={'ngon ngu lap trinh':'Ngôn ngữ lập trình','framework & thu vien':'Framework & thư viện',
             'framework & libraries':'Framework & thư viện','cong cu phat trien':'Công cụ phát triển'}
    return aliases.get(fold(fallback or '').strip(),fallback) or 'Kỹ năng khác'


def group_skills(entries):
    grouped={}
    for entry in entries:
        for item in entry.get('items',[]):
            label=category(item,entry.get('group'))
            # Language details appended to an existing language group stay with it.
            if (entry.get('group') or '').startswith('Ngoại ngữ') and not LANGUAGE.search(fold(item)):
                label=entry['group']
            if label not in grouped: grouped[label]=dict(group=label,items=[])
            if item not in grouped[label]['items']: grouped[label]['items'].append(item)
    return list(grouped.values())


def language_missing(intake):
    entries=intake['profile']['skills']; skipped=intake.get('skipped',[])
    languages=[(i,e) for i,e in enumerate(entries) if language_key(e)]
    if not languages:
        return [] if 'skills.languages' in skipped else ['skills.languages']
    fields=[]
    checks=intake.get('skill_language_checks',{})
    for i,entry in languages:
        value=' '.join(fold(x) for x in entry['items'])
        state=checks.get(language_key(entry),{})
        has_cert=bool(CERT.search(value))
        scores = re.findall(r'\b(ielts|toeic|toefl)\s*(?:(?:overall|band|dat|duoc|:)\s*)?(\d+(?:[.,]\d+)?)\b',value)
        has_score = any(0 <= float(score.replace(',','.')) <= {'ielts':9,'toeic':990,'toefl':120}[exam] for exam,score in scores)
        has_level=bool(LEVEL.search(value)) or has_score
        if not has_level and not state.get('level') and f'skills.{i}.level' not in skipped: fields.append(f'skills.{i}.level')
        if not has_cert and not state.get('certificate') and f'skills.{i}.certificate' not in skipped: fields.append(f'skills.{i}.certificate')
    return fields


def skill_question(path,intake):
    if path=='skills.languages':
        return 'Phần ngoại ngữ chưa có thông tin. Bạn sử dụng được ngoại ngữ nào và ở mức nào (ví dụ giao tiếp hoặc đọc hiểu tài liệu)? Nếu có chứng chỉ, kể tên, điểm/cấp độ và thời điểm thi nếu nhớ. Nếu chưa có ngoại ngữ muốn đưa vào CV, nhắn “chưa có ngoại ngữ” hoặc “bỏ qua”.'
    parts=path.split('.')
    if len(parts)==3 and parts[0]=='skills' and parts[2] in {'level','certificate'}:
        entry=intake['profile']['skills'][int(parts[1])]
        name=next((x for x in entry['items'] if LANGUAGE.search(fold(x))), 'ngoại ngữ này')
        if parts[2]=='level': return f'Với {name}, bạn đang sử dụng ở mức nào hoặc làm được việc gì: giao tiếp, đọc tài liệu, viết email…? Chỉ mô tả đúng khả năng; chưa rõ thì nhắn “bỏ qua”.'
        return f'Với {name}, bạn đã có chứng chỉ nào chưa? Nếu có, kể tên và điểm/cấp độ; có thể thêm thời điểm thi. Nếu chưa có, nhắn “chưa có chứng chỉ”; phần ngoại ngữ và mức sử dụng vẫn được giữ nguyên.'
    return None


def no_certificate(text):
    return bool(re.fullmatch(r'(?:(?:minh|toi|em) )?(?:chua|khong)(?: co)? chung chi(?: nao)?(?: ca)?(?: ngoai ngu)?(?: nhe| a)?',fold(' '.join(text.split())).strip(' .!…')))


def skill_signal(path,text):
    plain=fold(' '.join(text.split())).strip(' .!…')
    if (path=='skills.languages' or (path.startswith('skills.') and path.endswith('.level'))) and no_certificate(text):
        return IntakeSignal(kind='explain',section='skills',evidence=text)
    if path=='skills.languages' and re.fullmatch(r'(?:(?:minh|toi|em) )?(?:chua co ngoai ngu|khong co ngoai ngu|khong them ngoai ngu|chua co|khong co|bo qua|de sau)',plain):
        return IntakeSignal(kind='skip',section='skills',evidence=text)
    if path.endswith('.certificate') and path.startswith('skills.') and re.fullmatch(r'(?:(?:minh|toi|em) )?(?:chua|khong)(?: co)?(?: chung chi(?: nao)?(?: ca)?)?(?: ngoai ngu)?(?: nhe| a)?',plain):
        return IntakeSignal(kind='skip',section='skills',evidence=text)
    return None


def skill_answer(profile,path,text):
    plain=fold(text)
    if re.search(r'[?]|\b(?:la sao|vi du|gia su|chua|khong|bo qua|de sau|het roi)\b',plain): return None
    parts=path.split('.')
    if len(parts)==3 and parts[0]=='skills' and parts[2] in {'level','certificate'}:
        if parts[2]=='level' and not (LEVEL.search(plain) or CERT.search(plain)): return None
        if parts[2]=='certificate' and not CERT.search(plain): return None
        return IntentDecision(intent='build_cv',reply='Mình đã ghi nhận thông tin ngoại ngữ bạn vừa cung cấp.',updates=[ProfilePatch(section='skills',index=int(parts[1]),field='items',operation='append',value=[text.strip()],evidence=text)])
    if path in {'skills','skills.languages'}:
        labelled = labelled_skills(text)
        if labelled:
            updates=[]
            for offset,(label,items) in enumerate(labelled):
                index=len(profile['skills'])+offset
                updates.extend([
                    ProfilePatch(section='skills',index=index,field='group',value=label,evidence=text),
                    ProfilePatch(section='skills',index=index,field='items',value=items,evidence=text),
                ])
            return IntentDecision(intent='build_cv',updates=updates)
        # Clear skill lists use only verbatim items. Unknown or mixed statements go to the model.
        raw=re.sub(r'^(?:(?:mình|tôi|em)\s+)?(?:dùng được|sử dụng được|biết|dùng)\s+', '',text.strip(),flags=re.I)
        items=skill_items(raw)
        known=set().union(*GROUPS.values())
        if not items or not all(fold(x).split('(',1)[0].strip() in known or LANGUAGE.search(fold(x)) for x in items): return None
        start=len(profile['skills'])
        return IntentDecision(intent='build_cv',updates=[ProfilePatch(section='skills',index=start,field='items',value=items,evidence=text)])
    return None


def labelled_skills(text):
    headers=list(re.finditer(r'(Ngôn ngữ lập trình|Framework\s*&\s*(?:thư viện|libraries)|Công cụ phát triển)\s*:',text,re.I))
    if not headers or text[:headers[0].start()].strip(' ,;\n'):
        return None
    groups=[]
    for i,header in enumerate(headers):
        content=text[header.end():headers[i+1].start() if i+1<len(headers) else len(text)].strip(' ,;\n')
        items=skill_items(content)
        if not items:return None
        groups.append((header[1].strip(),items))
    return groups if len(groups)<=10 else None


def skill_items(content):
    items=[];start=depth=0
    for i,char in enumerate(content):
        if char in '([':depth+=1
        elif char in ')]':depth=max(0,depth-1)
        elif char in ',;\n' and depth==0:
            value=content[start:i].strip()
            if value:items.append(value)
            start=i+1
    value=content[start:].strip()
    if value:items.append(value)
    return items


def wording_request(text, path=''):
    plain = fold(' '.join(text.split()))
    query = bool(re.search(r'\b(?:viet|ghi|dien|dien dat|mo ta|goi)\b.{0,65}\b(?:gi|the nao|ra sao|phu hop|chuyen nghiep|ngan gon)\b',plain))
    role = clarification_topic(text)=='role' or (path.endswith(('.role','.job_title')) and not re.search(r'\bcv\b',plain) and clarification_topic(text) is None)
    return query and role


def suggestion_acceptance(text):
    plain = fold(' '.join(text.split())).strip(' .!')
    if plain in {'ap dung','dong y'}: return True
    return bool(re.fullmatch(r'(?:(?:dung roi|ok|duoc|u),? )?(?:dung|su dung|chon|lay|ghi|viet|dien|ap dung|cap nhat) (?:cau (?:nay|do)|goi y (?:nay|do)|nhu vay|vay)(?: vao cv)?(?: giup (?:minh|toi|em))?(?: di| nhe| nha| a)?',plain))


def fingerprint(entry):
    return hashlib.sha256(json.dumps(entry,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def propose_role(intake, text, path):
    projects = intake['profile']['project']
    parts = path.split('.')
    index = int(parts[1]) if len(parts)==3 and parts[0]=='project' and parts[1].isdigit() else (0 if len(projects)==1 else None)
    if index is None or index >= len(projects):
        return 'Bạn muốn gợi ý câu chữ cho dự án nào? Bạn nhắc tên dự án nhé; mình sẽ giữ nguyên thông tin hiện tại.',None
    entry = projects[index]
    plain = fold(' '.join([text,entry.get('role') or '']))
    all_work = bool(re.search(r'\b(?:lam het|toan bo|tat ca|mot minh|tu lam)\b',plain))
    if all_work:
        personal = 'du an ca nhan' in plain or 'ca nhan' in fold(entry.get('project_type') or '')
        value = 'Tự thực hiện toàn bộ dự án' + (' cá nhân' if personal else '')
        explanation = 'Cách này mô tả phạm vi bạn đảm nhận; không cần tự gán chức danh trưởng nhóm hay full-stack, và cũng chưa khẳng định các công nghệ hoặc công việc cụ thể.'
    elif entry.get('role'):
        value = entry['role']
        explanation = 'Bạn có thể dùng mô tả phần mình thực sự phụ trách thay vì đặt thêm chức danh.'
    else:
        return 'Vai trò nên ghi bằng phần bạn thực sự phụ trách, không cần một chức danh lớn. Bạn kể phần mình làm, mình sẽ giúp diễn đạt lại gọn hơn; bản nháp hiện tại chưa thay đổi.',None
    reply = f'Với trường hợp bạn mô tả, có thể ghi vai trò: “{value}”. {explanation} Đây mới là gợi ý, chưa áp dụng vào CV. Nếu câu này đúng với bạn, nhắn “dùng câu này” để áp dụng.'
    return reply,dict(section='project',index=index,field='role',value=value,entry_fingerprint=fingerprint(entry))


def confirm_role(intake, text):
    result = deepcopy(intake)
    if not suggestion_acceptance(text): return result,'Mình chưa áp dụng gợi ý vì bạn chưa xác nhận dùng câu này.',False
    proposal = result.pop('pending_role_wording',None)
    if not proposal:
        return result,'Hiện chưa có câu gợi ý cụ thể để áp dụng. Bạn muốn mình gợi ý cách viết vai trò cho dự án nào?',False
    index = proposal['index']
    entries = result['profile']['project']
    if index >= len(entries) or fingerprint(entries[index]) != proposal['entry_fingerprint']:
        return result,'Thông tin dự án đã thay đổi sau lúc mình gợi ý. Mình chưa áp dụng câu cũ; bạn có thể yêu cầu gợi ý lại theo thông tin mới.',False
    entries[index]['role'] = proposal['value']
    result['profile'] = MasterProfile.model_validate(result['profile']).model_dump(mode='json')
    result['skipped'] = [p for p in result.get('skipped',[]) if p not in {'project',f'project.{index}.role'}]
    result['revision'] = result.get('revision',0)+1
    result.pop('draft_id',None)
    result['last_wording_confirmation'] = dict(index=index,value=proposal['value'],confirmation=text)
    return result,f'Đã áp dụng vai trò “{proposal["value"]}” theo xác nhận của bạn.',True
