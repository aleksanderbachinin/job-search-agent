"""Версии документов отклика: строка в таблице packages и папка `root/<slug>/v<N>/` с файлами.

Версия — это резюме, письмо или (у старых и собранных на Mac) оба. Файлы лежат только те, что
относятся к собранному (папки 0o700, файлы 0o600: внутри текст резюме и письма, правки и контакты):
  resume.json, experience_map.json — черновик резюме и карта требований как есть;
  resume.md, letter.md, experience_map.md — для чтения глазами;
  <filename>.pdf — резюме;
  check.json — всё остальное из BuiltPackage (язык, тип роли, письмо, removed и warnings с деталями);
  feedback.txt — правка Александра, если была.

В события идут только коды и числа: `Violation.detail` и warnings содержат сгенерированный текст,
поэтому подробности лежат на диске, а в `package_ready` — пути с кодами и число предупреждений.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from .db import Database
from .factcheck import Violation
from .facts import FactBase
from .package import BuiltPackage, Kind
from .package_models import LetterDraft, RequirementMap, ResumeDraft
from .pdf import LOCATION_LINE, Contacts, to_markdown

log = logging.getLogger(__name__)

_SLUG = re.compile(r"[\w][\w.-]*")
LETTER_FILE = "letter.md"
RESUME_FILES = ("resume.md", "experience_map.md")  # рядом с PDF
_STATUS_LABEL = {"closed": "закрыто", "partial": "частично", "gap": "пробел"}


def _write(path: Path, data: bytes) -> None:
    """Файл появляется целиком: сбой посреди записи не оставит обрывка письма или резюме."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)  # от прошлого сбоя, возможно с другими правами
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _write_text(path: Path, text: str) -> None:
    _write(path, text.encode("utf-8"))


def _write_json(path: Path, obj: Any) -> None:
    _write_text(path, json.dumps(obj, ensure_ascii=False, indent=2))


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def map_to_markdown(req_map: RequirementMap) -> str:
    """Требования вакансии и чем они закрыты; пробелы честно отдельным списком."""
    lines = ["# Карта требований", "", f"Тип вакансии: {req_map.role_type}", ""]
    for r in req_map.requirements:
        facts = ", ".join(r.facts) if r.facts else "нет в опыте"
        lines.append(f"- [{_STATUS_LABEL[r.status]}] {r.text} ({facts})")
    gaps = [r.text for r in req_map.requirements if r.status == "gap"]
    lines += ["", "## Пробелы"]
    lines += [f"- {t}" for t in gaps] or ["Нет."]
    return "\n".join(lines) + "\n"


def save_files(path: Path, files: dict[str, bytes]) -> None:
    """Файлы в папку, доступную только владельцу. Имена — без путей: они приходят и с сервера."""
    if any(Path(name).name != name for name in files):
        raise ValueError("недопустимое имя файла")
    _private_dir(path)
    for name, data in files.items():
        _write(path / name, data)


def document_files(built: BuiltPackage, fb: FactBase, contacts: Contacts) -> dict[str, bytes]:
    """Файлы для чтения глазами. У резюме: PDF, resume.md и experience_map.md, у письма: letter.md.

    Строка места и языков в resume.md — по языку пакета, как в PDF.
    """
    files = {}
    if built.resume is not None:
        if Path(built.filename).name != built.filename:
            raise ValueError("недопустимое имя PDF")
        contacts = replace(contacts, location_line=LOCATION_LINE[built.lang])
        files[built.filename] = built.pdf
        files["resume.md"] = to_markdown(built.resume, fb, contacts, built.lang).encode("utf-8")
        files["experience_map.md"] = map_to_markdown(built.req_map).encode("utf-8")
    if built.letter is not None:
        files[LETTER_FILE] = built.letter_text.encode("utf-8")
    return files


def package_files(path: Path) -> tuple[str | None, dict[str, bytes]]:
    """Имя PDF (None у письма) и файлы для чтения глазами: их Mac кладёт в папку откликов."""
    check = json.loads((path / "check.json").read_text(encoding="utf-8"))
    filename, names = check["filename"], []
    if filename is not None:
        if Path(filename).name != filename:
            raise ValueError("недопустимое имя PDF")
        names += [filename, *RESUME_FILES]
    if check["letter"] is not None:
        names.append(LETTER_FILE)
    return filename, {name: (path / name).read_bytes() for name in names}


class PackageStore:
    def __init__(self, db: Database, root: Path, fb: FactBase, contacts: Contacts):
        self.db = db
        self.root = root
        self.fb = fb  # нужен для дат мест работы в resume.md
        self.contacts = contacts

    def _dir(self, slug: str, version: int) -> Path:
        if not _SLUG.fullmatch(slug) or slug.startswith(".."):
            raise ValueError("недопустимый slug")
        return self.root / slug / f"v{version}"

    async def start(
        self, slug: str, base_version: int | None = None, feedback: str | None = None, kind: Kind = "full"
    ) -> int:
        """Новая версия. Правка сразу ложится на диск: сборка ждёт очереди и переживает перезапуск."""
        self._dir(slug, 1)  # проверка slug до записи в базу
        version = await self.db.create_package(slug, base_version, kind)
        if feedback:
            path = self._dir(slug, version)
            try:
                for d in (self.root, path.parent, path):
                    _private_dir(d)
                _write_text(path / "feedback.txt", feedback)
            except OSError as err:  # соберётся и так, не переживёт только перезапуск
                log.warning("пакет %s v%d: правка не сохранена (%s)", slug, version, type(err).__name__)
        return version

    def feedback(self, slug: str, version: int) -> str | None:
        try:
            return (self._dir(slug, version) / "feedback.txt").read_text(encoding="utf-8")
        except OSError:
            return None

    async def save(self, slug: str, version: int, built: BuiltPackage, feedback: str | None) -> Path:
        path = self._dir(slug, version)
        files = document_files(built, self.fb, self.contacts)
        for d in (self.root, path.parent):
            _private_dir(d)
        save_files(path, files)
        if built.resume is not None:
            _write_json(path / "resume.json", built.resume.model_dump())
        _write_json(path / "experience_map.json", built.req_map.model_dump())
        _write_json(
            path / "check.json",
            {
                "lang": built.lang,
                "role_type": built.role_type,
                "filename": built.filename,
                "cut_steps": built.cut_steps,
                "removed": [asdict(v) for v in built.removed],
                "job_employers": built.job_employers,
                "template": built.template,
                "warnings": built.warnings,
                "letter": built.letter.model_dump() if built.letter is not None else None,
            },
        )
        if feedback:
            _write_text(path / "feedback.txt", feedback)
        await self.db.set_package(slug, version, status="ready", path=str(path))
        await self.db.log_event(
            "package_ready",
            slug,
            version=version,
            kind=built.kind,
            removed=[{"path": v.path, "code": v.code} for v in built.removed],
            warnings=len(built.warnings),
            cut_steps=built.cut_steps,
        )
        return path

    async def fail(self, slug: str, version: int, code: str) -> None:
        """code — короткий код (composition, timeout, api_error), не текст исключения."""
        await self.db.set_package(slug, version, status="failed")
        await self.db.log_event("package_failed", slug, version=version, code=code)

    async def load(self, slug: str, version: int) -> BuiltPackage:
        path = self._dir(slug, version)
        check = json.loads((path / "check.json").read_text(encoding="utf-8"))
        filename, files = package_files(path)
        resume = None
        if filename is not None:
            resume = ResumeDraft.model_validate_json((path / "resume.json").read_bytes())
        return BuiltPackage(
            lang=check["lang"],
            role_type=check["role_type"],
            req_map=RequirementMap.model_validate_json((path / "experience_map.json").read_bytes()),
            resume=resume,
            letter=LetterDraft.model_validate(check["letter"]) if check["letter"] is not None else None,
            letter_text=files.get(LETTER_FILE, b"").decode("utf-8"),
            pdf=files.get(filename),
            filename=filename,
            removed=[Violation(**v) for v in check["removed"]],
            warnings=check["warnings"],
            cut_steps=check["cut_steps"],
            job_employers=check.get("job_employers", []),
            template=check.get("template"),
        )
