"""Decode and retarget calibrated Cascadeur world rotations to a drawing figure."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from .hand_joints import HAND_JOINTS, hand_parent_overrides, hand_side
from .kinematics import angles_from_matrix, rotation, world_matrices
from .model import JOINTS, FigurePose, load_asset

MAX_CASCADEUR_POSE_BYTES = 16_384
_BODY_JOINTS = frozenset(
    {"pelvis", "chest", "head"}
    | {
        f"{side}_{part}"
        for side in ("left", "right")
        for part in ("shoulder", "elbow", "wrist", "hip", "knee", "ankle")
    }
)
_FIGURE_BONES = JOINTS | HAND_JOINTS
_FRAME_KEYS = {"version", "session", "sequence", "reference", "pose"}
_IDENTITY = np.eye(3)
# Both systems use +X for the character's left and +Y up. LoomStroke faces -Z.
_SOURCE_TO_FIGURE = np.diag((1, 1, -1))


@dataclass(frozen=True, eq=False)
class CascadeurPoseFrame:
    session: str
    sequence: int
    reference: dict[str, np.ndarray]
    pose: dict[str, np.ndarray]


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate Cascadeur frame member")
    return result


def _rotation_map(values: dict[str, Any]) -> dict[str, np.ndarray]:
    result = {}
    for joint, raw in values.items():
        if (
            not isinstance(raw, list)
            or len(raw) != 3
            or any(not isinstance(row, list) or len(row) != 3 for row in raw)
            or any(
                type(value) not in (int, float) or not -1.001 <= value <= 1.001
                for row in raw
                for value in row
            )
        ):
            raise ValueError(f"Invalid Cascadeur rotation for {joint}")
        matrix = np.asarray(raw, dtype=float)
        if not np.allclose(matrix.T @ matrix, _IDENTITY, atol=1e-3, rtol=0) or (
            np.linalg.det(matrix) <= 0
        ):
            raise ValueError(f"Invalid Cascadeur rotation for {joint}")
        matrix.flags.writeable = False
        result[joint] = matrix
    return result


def decode_cascadeur_pose(payload: bytes) -> CascadeurPoseFrame:
    """Validate a bounded UTF-8 datagram before it can affect the active figure."""
    if len(payload) > MAX_CASCADEUR_POSE_BYTES:
        raise ValueError("Cascadeur frame is too large")
    try:
        data = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_members)
    except (ValueError, RecursionError) as error:
        raise ValueError("Invalid Cascadeur frame JSON") from error
    if not isinstance(data, dict) or data.keys() != _FRAME_KEYS:
        raise ValueError("Invalid Cascadeur frame fields")
    version, session, sequence = data["version"], data["session"], data["sequence"]
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported Cascadeur frame version")
    if not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{32}", session):
        raise ValueError("Invalid Cascadeur session")
    if type(sequence) is not int or not 0 <= sequence < 2**53:
        raise ValueError("Invalid Cascadeur frame sequence")
    reference, pose = data["reference"], data["pose"]
    if not isinstance(reference, dict) or not isinstance(pose, dict):
        raise ValueError("Invalid Cascadeur joint maps")
    if reference.keys() != pose.keys() or not _BODY_JOINTS <= pose.keys() <= _FIGURE_BONES.keys():
        raise ValueError("Incomplete or unknown Cascadeur joints")
    return CascadeurPoseFrame(session, sequence, _rotation_map(reference), _rotation_map(pose))


def retarget_cascadeur_pose(frame: CascadeurPoseFrame, target_reference: FigurePose) -> FigurePose:
    """Map source world-space rotation changes onto a matched reference stance."""
    asset = load_asset(target_reference.model)
    indices = {name: index for index, name in enumerate(asset.names)}
    body_angles = dict(target_reference.rotations)
    streamed_hands = {hand_side(joint) for joint in frame.pose.keys() & HAND_JOINTS.keys()}
    # A previously applied finger or palm pose must not become the new
    # calibration for fingers that the incoming stream controls.
    hand_angles = {
        joint: angles
        for joint, angles in target_reference.hand_rotations.items()
        if joint not in frame.pose
        and ("_palm_" not in joint or hand_side(joint) not in streamed_hands)
    }
    for joint in frame.pose:
        if "_palm_" in joint:
            # Use the same palm-to-finger tree for the calibrated and incoming poses.
            hand_angles.setdefault(joint, (0.0, 0.0, 0.0))
    parent_overrides = hand_parent_overrides(hand_angles, indices)
    rest_angles = asset.rest[:, :3, :3].astype(float)
    reference_pose = replace(target_reference, hand_rotations=dict(hand_angles))
    reference_world = world_matrices(reference_pose, asset)[:, :3, :3]
    mapped = {indices[_FIGURE_BONES[joint]]: joint for joint in frame.pose}
    target_world: dict[int, np.ndarray] = {}

    def visit(index: int) -> np.ndarray:
        if index in target_world:
            return target_world[index]
        parent = int(parent_overrides.get(index, asset.parents[index]))
        parent_world = visit(parent) if parent >= 0 else _IDENTITY
        parent_reference = reference_world[parent] if parent >= 0 else _IDENTITY
        parent_rest = rest_angles[parent] if parent >= 0 else _IDENTITY
        joint = mapped.get(index)
        if joint is None:
            target_world[index] = parent_world @ parent_reference.T @ reference_world[index]
        else:
            world_delta = frame.pose[joint] @ frame.reference[joint].T
            desired = _SOURCE_TO_FIGURE @ world_delta @ _SOURCE_TO_FIGURE @ reference_world[index]
            rest_local = parent_rest.T @ rest_angles[index]
            angles = angles_from_matrix(rest_local.T @ parent_world.T @ desired)
            rotations = hand_angles if joint in HAND_JOINTS else body_angles
            rotations[joint] = angles
            target_world[index] = parent_world @ rest_local @ rotation(angles)
        return target_world[index]

    for index in mapped:
        visit(index)
    return replace(target_reference, rotations=body_angles, hand_rotations=hand_angles, pins={})
