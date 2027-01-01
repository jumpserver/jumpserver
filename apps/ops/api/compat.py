"""Compatibility aliases of the renamed job center resources (design 11.2, R1).

`adhocs/`, `playbooks/`, `playbook/<id>/file/` and `jobs/` keep answering with the same
shapes for one major version. They are the new viewsets under the old paths, hidden
from the API schema so new clients use `scripts/`, `projects/` and `job-templates/`.
"""
from .job import JobTemplateViewSet
from .project import ProjectFileViewSet, ProjectViewSet
from .script import ScriptViewSet

__all__ = ['AdHocCompatViewSet', 'PlaybookCompatViewSet', 'PlaybookFileCompatViewSet', 'JobCompatViewSet']


class AdHocCompatViewSet(ScriptViewSet):
    schema_hidden = True


class PlaybookCompatViewSet(ProjectViewSet):
    schema_hidden = True


class PlaybookFileCompatViewSet(ProjectFileViewSet):
    schema_hidden = True


class JobCompatViewSet(JobTemplateViewSet):
    schema_hidden = True
    # Older clients post quick command values without their definitions.
    allow_legacy_quick_parameters = True
