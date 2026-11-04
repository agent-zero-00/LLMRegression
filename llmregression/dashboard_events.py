"""Bounded browser-reported interactions; never model outcomes or free text."""
from collections import deque
from pathlib import Path
import re
import threading
import time
from .data import ValidationError
from .logging_utils import get_logger

logger=get_logger(__name__)


class BrowserEvents:
    def __init__(self,assets: Path,pages):
        self.pages=frozenset(pages)
        self.controls={'page','button','link','disclosure','case','chart','row-action'}
        for name in set(pages.values()):
            self.controls.update(re.findall(r'\bid="([A-Za-z][A-Za-z0-9_-]*)"',(assets/name).read_text(encoding='utf-8')))
        self.lock=threading.Lock();self.recent=deque()

    def record(self,event):
        if not isinstance(event,dict) or not {'page','action','control'}<=set(event) or set(event)-{'page','action','control','entity_id','case_id'}:
            raise ValidationError('Browser event fields are invalid; free-text values are not accepted')
        if any(not isinstance(value,str) for value in event.values()):raise ValidationError('Browser event fields must be bounded strings')
        if event['page'] not in self.pages or event['action'] not in {'page_view','click','change','expand','collapse'} or event['control'] not in self.controls:
            raise ValidationError('Browser event page/action/control is not supported')
        if 'entity_id' in event and not re.fullmatch(r'(?:dashboard_ollama_[ab]_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}|judge_[0-9a-f]{32}|qa_[0-9a-f]{32})',event['entity_id']):raise ValidationError('Browser event entity identity is invalid')
        if 'case_id' in event and not re.fullmatch(r'gsm8k_[0-9]{4}',event['case_id']):raise ValidationError('Browser event case identity is invalid')
        now=time.monotonic()
        with self.lock:
            while self.recent and now-self.recent[0]>10:self.recent.popleft()
            if len(self.recent)>=120:return False
            self.recent.append(now)
        logger.info('event=ui.interaction source=browser_reported page=%s action=%s control=%s entity=%s case=%s; not proof of backend success',event['page'],event['action'],event['control'],event.get('entity_id','-'),event.get('case_id','-'))
        return True
