"""Prepare complete layer commands for opening and appending a CLIP document."""

from loomstroke.io import clip_document_reader

from .psd_import_command import ClipTextNeedsComposite, PsdImportCommand


def prepare_clip_import(path, validate_image, *, mask_canvas_size=None):
    options = {} if mask_canvas_size is None else {"mask_canvas_size": mask_canvas_size}
    clip = clip_document_reader.read_clip_document(path, validate_image=validate_image, **options)
    try:
        return clip, PsdImportCommand(clip.data, description=path.name)
    except ClipTextNeedsComposite:
        clip = clip_document_reader.read_clip_document(
            path, validate_image=validate_image, composite_only=True
        )
        return clip, PsdImportCommand(clip.data, description=path.name)
