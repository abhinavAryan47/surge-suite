import json
from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.utils import timezone
from datetime import timedelta
from django.contrib.auth.models import User

from .models import (
    Workspace,
    WorkspaceMembership,
    WorkspaceSkill,
    WorkspaceContextItem,
    WorkspaceAuditLog,
)
from .serializers import (
    WorkspaceSerializer,
    WorkspaceMembershipSerializer,
    WorkspaceSkillSerializer,
    WorkspaceContextItemSerializer,
    WorkspaceAuditLogSerializer,
    UserSerializer,
)
from .permissions import (
    IsWorkspaceOwner, IsWorkspaceMember, IsAuthenticatedOr401,
    IsWorkspaceAdminOrOwner, IsWorkspaceWriter
)
from .rbac import (
    ROLE_OWNER,
    ROLE_ADMIN,
    ROLE_MEMBER,
    ROLE_VIEWER,
    PERM_SETTINGS_EDIT,
    PERM_CONTEXT_WRITE,
    PERM_CONTEXT_DELETE,
    get_user_workspace_role,
    has_workspace_permission,
    can_manage_member_action,
)
from users.models import UserProfile, get_or_create_user_profile, normalize_surge_uid, is_valid_surge_uid
from users.services.mongo_sync import mongo_store

class WorkspaceViewSet(viewsets.ModelViewSet):
    queryset = Workspace.objects.all()
    serializer_class = WorkspaceSerializer
    permission_classes = [IsAuthenticatedOr401]

    def get_queryset(self):
        # Return only workspaces where user is owner or active member, and not archived
        user = self.request.user
        queryset = Workspace.objects.filter(
            owner=user
        ) | Workspace.objects.filter(
            memberships__user=user,
            memberships__status=WorkspaceMembership.STATUS_ACTIVE,
        )
        # Exclude archived from normal list
        return queryset.filter(is_archived=False).distinct()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user

        # Concurrency control: select_for_update to lock user row
        try:
            with transaction.atomic():
                User.objects.select_for_update().get(id=user.id)
                # Count all workspaces owned by the user (including archived ones)
                owned_count = Workspace.objects.filter(owner=user).count()
                if owned_count >= 5:
                    return Response(
                        {"error": "You have reached the maximum limit of 5 owned workspaces (including archived ones)."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # Save workspace
                workspace = Workspace.objects.create(
                    name=serializer.validated_data['name'],
                    owner=user
                )
        except Exception as e:
            return Response(
                {"error": f"Workspace creation failed: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        mongo_store.sync_workspace(workspace)
        response_serializer = self.get_serializer(workspace)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    def retrieve(self, request, *args, **kwargs):
        # We need to perform the retrieve with custom permissions
        instance = get_object_or_404(Workspace, pk=kwargs.get('pk'))
        
        # Check permissions manually to support 403 and 404 precisely
        self.check_object_permissions(request, instance)

        if instance.is_archived:
            return Response(
                {"error": "This workspace has been archived and cannot be normally accessed."},
                status=status.HTTP_403_FORBIDDEN
            )

        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def update(self, request, *args, **kwargs):
        instance = get_object_or_404(Workspace, pk=kwargs.get('pk'))
        self.check_object_permissions(request, instance)

        if instance.is_archived:
            return Response(
                {"error": "Cannot update an archived workspace."},
                status=status.HTTP_403_FORBIDDEN
            )

        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        # Destructive delete is blocked
        return Response(
            {"error": "Workspaces cannot be deleted directly. Use the archive endpoint instead."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED
        )

    def get_permissions(self):
        # Determine permission based on action
        if self.action in [
            'retrieve', 'workspace_settings', 'dm',
            'skills', 'context', 'context_summary', 'remove_context', 'members'
        ]:
            return [IsAuthenticatedOr401(), IsWorkspaceMember()]
        elif self.action in ['remove_skill', 'member_detail', 'audit_logs']:
            return [IsAuthenticatedOr401(), IsWorkspaceAdminOrOwner()]
        elif self.action in [
            'update', 'partial_update', 'destroy', 'archive', 'restore',
            'transfer_ownership'
        ]:
            return [IsAuthenticatedOr401(), IsWorkspaceOwner()]
        return [IsAuthenticatedOr401()]

    # --- Archival & Restoration Actions ---

    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticatedOr401, IsWorkspaceOwner])
    def archive(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)
        if workspace.is_archived:
            return Response(
                {"error": "Workspace is already archived."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        now = timezone.now()
        workspace.is_archived = True
        workspace.archived_at = now
        workspace.scheduled_deletion_at = now + timedelta(days=30)
        workspace.save()

        serializer = self.get_serializer(workspace)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticatedOr401, IsWorkspaceOwner])
    def restore(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        # Check deadline before restoring
        if workspace.scheduled_deletion_at and workspace.scheduled_deletion_at <= timezone.now():
            return Response(
                {"error": "This workspace has passed the 30-day recovery deadline and cannot be restored."},
                status=status.HTTP_404_NOT_FOUND
            )

        if not workspace.is_archived:
            return Response(
                {"error": "Workspace is not archived."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        workspace.is_archived = False
        workspace.archived_at = None
        workspace.scheduled_deletion_at = None
        workspace.save()

        serializer = self.get_serializer(workspace)
        return Response(serializer.data, status=status.HTTP_200_OK)

    # --- Membership Management Actions ---

    @action(detail=False, methods=['get'], url_path='archived', permission_classes=[IsAuthenticatedOr401])
    def list_archived_workspaces(self, request):
        queryset = Workspace.objects.filter(
            owner=request.user,
            is_archived=True
        )
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='resolve-uid', permission_classes=[IsAuthenticatedOr401])
    def resolve_uid(self, request):
        """
        GET /api/v1/workspaces/resolve-uid/?uid=usr_xxxxxx
        Resolves a registered user's public identity by exact Surge UID.
        Never exposes biometric embeddings, passwords, or internal DB IDs.
        """
        raw_uid = request.query_params.get('uid', '')
        uid = normalize_surge_uid(raw_uid)
        if not uid:
            return Response(
                {"error": "A Surge UID (e.g. usr_a7k9m2) is required."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if not is_valid_surge_uid(uid):
            return Response(
                {"error": "Invalid Surge UID format. Expected 'usr_' followed by up to 6 alphanumeric characters."},
                status=status.HTTP_400_BAD_REQUEST
            )

        profile = UserProfile.objects.select_related('user').filter(surge_uid=uid).first()
        if not profile or not profile.user.is_active:
            return Response(
                {"error": f"No registered Surge Suite user found for UID '{uid}'."},
                status=status.HTTP_404_NOT_FOUND
            )

        return Response({
            "surge_uid": profile.surge_uid,
            "name": profile.display_name,
            "joined_at": profile.created_at.isoformat(),
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='users', permission_classes=[IsAuthenticatedOr401])
    def list_all_users(self, request):
        from django.conf import settings
        if not (getattr(settings, 'DEBUG', False) and getattr(settings, 'ENABLE_DEMO_ACCOUNTS', False)):
            return Response(
                {"error": "Global user directory listing is disabled. Look up members by their Surge UID using /workspaces/resolve-uid/."},
                status=status.HTTP_403_FORBIDDEN
            )
        users = User.objects.exclude(id=request.user.id)
        serializer = UserSerializer(users, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get', 'post'], url_path='members', permission_classes=[IsAuthenticatedOr401, IsWorkspaceMember])
    def members(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        if request.method == 'GET':
            memberships = workspace.memberships.select_related('user').all().order_by('created_at')
            serializer = WorkspaceMembershipSerializer(memberships, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)

        # POST: Add member (OWNER always; ADMIN when allow_admin_member_management is enabled)
        role = str(request.data.get('role') or WorkspaceMembership.ROLE_MEMBER).upper().strip()
        raw_surge_uid = request.data.get('surge_uid')
        raw_user_id = request.data.get('user_id')

        # Validate actor permissions first so unauthorized callers always receive 403
        pre_allowed, pre_err, pre_status = can_manage_member_action(
            actor=request.user,
            workspace=workspace,
            action="add",
            desired_role=role,
        )
        if not pre_allowed:
            return Response({"error": pre_err}, status=pre_status)

        target_user = None
        if raw_surge_uid is not None and str(raw_surge_uid).strip():
            uid = normalize_surge_uid(str(raw_surge_uid))
            if not is_valid_surge_uid(uid):
                return Response(
                    {"error": "Invalid Surge UID format. Expected 'usr_' followed by up to 6 alphanumeric characters."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            profile = UserProfile.objects.select_related('user').filter(surge_uid=uid).first()
            if not profile or not profile.user.is_active:
                return Response(
                    {"error": f"No registered user found with Surge UID '{uid}'."},
                    status=status.HTTP_404_NOT_FOUND
                )
            target_user = profile.user
        elif raw_user_id is not None and str(raw_user_id).strip():
            raw_str = str(raw_user_id).strip()
            if is_valid_surge_uid(raw_str):
                profile = UserProfile.objects.select_related('user').filter(surge_uid=normalize_surge_uid(raw_str)).first()
                target_user = profile.user if profile else None
            else:
                try:
                    target_user = User.objects.filter(pk=int(raw_str)).first()
                except (ValueError, TypeError):
                    target_user = None
            if not target_user:
                return Response(
                    {"error": "Target user does not exist."},
                    status=status.HTTP_404_NOT_FOUND
                )
        else:
            return Response(
                {"error": "A valid surge_uid is required to add a workspace member."},
                status=status.HTTP_400_BAD_REQUEST
            )

        allowed, err_msg, err_status = can_manage_member_action(
            actor=request.user,
            workspace=workspace,
            action="add",
            target_user=target_user,
            desired_role=role,
        )
        if not allowed:
            return Response({"error": err_msg}, status=err_status)

        if WorkspaceMembership.objects.filter(workspace=workspace, user=target_user).exists():
            return Response(
                {"error": "User is already a member of this workspace."},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            membership = WorkspaceMembership.objects.create(
                workspace=workspace,
                user=target_user,
                role=role,
                status=WorkspaceMembership.STATUS_ACTIVE,
            )
            target_profile = get_or_create_user_profile(target_user)
            WorkspaceAuditLog.objects.create(
                workspace=workspace,
                actor=request.user,
                target_user=target_user,
                action=WorkspaceAuditLog.ACTION_MEMBER_ADDED,
                details={
                    "target_surge_uid": target_profile.surge_uid,
                    "role": role,
                },
            )

        mongo_store.sync_membership(membership)
        response_serializer = WorkspaceMembershipSerializer(membership)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['patch', 'put', 'delete'], url_path=r'members/(?P<user_id>[^/.]+)', permission_classes=[IsAuthenticatedOr401, IsWorkspaceAdminOrOwner])
    def member_detail(self, request, pk=None, user_id=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        # Resolve target user by Surge UID or numeric PK
        target_user = None
        if is_valid_surge_uid(str(user_id)):
            profile = UserProfile.objects.select_related('user').filter(
                surge_uid=normalize_surge_uid(str(user_id))
            ).first()
            target_user = profile.user if profile else None
        else:
            try:
                target_user = User.objects.filter(pk=int(user_id)).first()
            except (ValueError, TypeError):
                target_user = None

        if target_user and target_user.id == workspace.owner_id:
            action_verb = "modify the role of" if request.method in ['PATCH', 'PUT'] else "remove"
            return Response(
                {"error": f"Cannot {action_verb} the workspace owner."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not target_user:
            return Response({"error": "Workspace member not found."}, status=status.HTTP_404_NOT_FOUND)

        membership = get_object_or_404(WorkspaceMembership, workspace=workspace, user=target_user)
        target_profile = get_or_create_user_profile(target_user)

        if request.method == 'DELETE':
            allowed, err_msg, err_status = can_manage_member_action(
                actor=request.user,
                workspace=workspace,
                action="remove",
                target_user=target_user,
                target_current_role=membership.role,
            )
            if not allowed:
                return Response({"error": err_msg}, status=err_status)

            previous_role = membership.role
            with transaction.atomic():
                membership.delete()
                WorkspaceAuditLog.objects.create(
                    workspace=workspace,
                    actor=request.user,
                    target_user=target_user,
                    action=WorkspaceAuditLog.ACTION_MEMBER_REMOVED,
                    details={
                        "target_surge_uid": target_profile.surge_uid,
                        "previous_role": previous_role,
                    },
                )
            mongo_store.delete_membership(workspace.id, target_user)
            return Response({"success": True, "message": "Member removed successfully."}, status=status.HTTP_200_OK)

        # PATCH / PUT: Update role
        role = str(request.data.get('role') or '').upper().strip()
        allowed, err_msg, err_status = can_manage_member_action(
            actor=request.user,
            workspace=workspace,
            action="update",
            target_user=target_user,
            target_current_role=membership.role,
            desired_role=role,
        )
        if not allowed:
            return Response({"error": err_msg}, status=err_status)

        previous_role = membership.role
        with transaction.atomic():
            membership.role = role
            membership.save(update_fields=['role'])
            WorkspaceAuditLog.objects.create(
                workspace=workspace,
                actor=request.user,
                target_user=target_user,
                action=WorkspaceAuditLog.ACTION_MEMBER_ROLE_CHANGED,
                details={
                    "target_surge_uid": target_profile.surge_uid,
                    "previous_role": previous_role,
                    "new_role": role,
                },
            )

        mongo_store.sync_membership(membership)
        response_serializer = WorkspaceMembershipSerializer(membership)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='transfer-ownership', permission_classes=[IsAuthenticatedOr401, IsWorkspaceOwner])
    def transfer_ownership(self, request, pk=None):
        """
        Explicit, protected operation for the current OWNER to transfer workspace ownership
        to an existing active workspace member. Previous owner becomes an ADMIN member.
        """
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        raw_uid = request.data.get('target_surge_uid') or request.data.get('surge_uid')
        raw_user_id = request.data.get('target_user_id') or request.data.get('user_id')

        target_user = None
        if raw_uid and str(raw_uid).strip():
            uid = normalize_surge_uid(str(raw_uid))
            if not is_valid_surge_uid(uid):
                return Response({"error": "Invalid Surge UID format."}, status=status.HTTP_400_BAD_REQUEST)
            profile = UserProfile.objects.select_related('user').filter(surge_uid=uid).first()
            target_user = profile.user if profile else None
        elif raw_user_id is not None:
            try:
                target_user = User.objects.filter(pk=int(raw_user_id)).first()
            except (ValueError, TypeError):
                target_user = None
        else:
            return Response(
                {"error": "target_surge_uid is required to transfer workspace ownership."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not target_user:
            return Response({"error": "Target user not found."}, status=status.HTTP_404_NOT_FOUND)

        if target_user.id == workspace.owner_id:
            return Response({"error": "Target user is already the owner of this workspace."}, status=status.HTTP_400_BAD_REQUEST)

        target_membership = WorkspaceMembership.objects.filter(
            workspace=workspace,
            user=target_user,
            status=WorkspaceMembership.STATUS_ACTIVE,
        ).first()
        if not target_membership:
            return Response(
                {"error": "Ownership can only be transferred to an existing active member of this workspace."},
                status=status.HTTP_400_BAD_REQUEST
            )

        previous_owner = workspace.owner
        prev_profile = get_or_create_user_profile(previous_owner)
        target_profile = get_or_create_user_profile(target_user)

        with transaction.atomic():
            User.objects.select_for_update().get(id=target_user.id)
            owned_count = Workspace.objects.filter(owner=target_user).count()
            if owned_count >= 5:
                return Response(
                    {"error": "Target user has already reached the maximum limit of 5 owned workspaces."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            target_membership.delete()
            workspace.owner = target_user
            workspace.save(update_fields=['owner', 'updated_at'])
            prev_membership, _ = WorkspaceMembership.objects.update_or_create(
                workspace=workspace,
                user=previous_owner,
                defaults={
                    'role': WorkspaceMembership.ROLE_ADMIN,
                    'status': WorkspaceMembership.STATUS_ACTIVE,
                },
            )
            WorkspaceAuditLog.objects.create(
                workspace=workspace,
                actor=request.user,
                target_user=target_user,
                action=WorkspaceAuditLog.ACTION_OWNERSHIP_TRANSFERRED,
                details={
                    "previous_owner_surge_uid": prev_profile.surge_uid,
                    "new_owner_surge_uid": target_profile.surge_uid,
                },
            )

        mongo_store.sync_workspace(workspace)
        mongo_store.sync_membership(prev_membership)
        serializer = self.get_serializer(workspace)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='audit-logs', permission_classes=[IsAuthenticatedOr401, IsWorkspaceAdminOrOwner])
    def audit_logs(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        logs = workspace.audit_logs.select_related('actor', 'target_user').all()[:100]
        serializer = WorkspaceAuditLogSerializer(logs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @staticmethod
    def _resolve_provider_api_key_for_discovery(user, provider_id, workspace_id=None):
        """
        Securely resolves a provider API key for backend-only model discovery.
        Follows the same precedence as inference: user -> workspace owner -> workspace admin.
        Only falls back to workspace owner/admin keys if `user` is an active member/owner.
        """
        from task.models import UserProviderCredential
        from task.utils.encryption import decrypt_value

        try:
            cred = UserProviderCredential.objects.get(user=user, provider=provider_id)
            key = decrypt_value(cred.encrypted_api_key)
            if key:
                return key
        except (UserProviderCredential.DoesNotExist, Exception):
            pass

        if not workspace_id:
            return None

        try:
            workspace = Workspace.objects.select_related('owner').get(pk=workspace_id)
        except (Workspace.DoesNotExist, ValueError, Exception):
            return None

        # Enforce RBAC: only active members/owner of this workspace may inherit owner/admin keys
        if get_user_workspace_role(user, workspace) not in (ROLE_OWNER, ROLE_ADMIN, ROLE_MEMBER, ROLE_VIEWER):
            return None

        if workspace.owner_id:
            try:
                cred = UserProviderCredential.objects.get(user=workspace.owner, provider=provider_id)
                key = decrypt_value(cred.encrypted_api_key)
                if key:
                    return key
            except (UserProviderCredential.DoesNotExist, Exception):
                pass

        admin_memberships = workspace.memberships.filter(
            role=WorkspaceMembership.ROLE_ADMIN,
            status=WorkspaceMembership.STATUS_ACTIVE,
        ).select_related('user')
        for membership in admin_memberships:
            try:
                cred = UserProviderCredential.objects.get(user=membership.user, provider=provider_id)
                key = decrypt_value(cred.encrypted_api_key)
                if key:
                    return key
            except (UserProviderCredential.DoesNotExist, Exception):
                continue

        return None

    @action(detail=False, methods=['get'], url_path='ai-providers', permission_classes=[IsAuthenticatedOr401])
    def ai_providers(self, request):
        from task.services.provider_catalog import get_all_providers_metadata

        providers = get_all_providers_metadata()
        for p_id, meta in providers.items():
            meta["models_endpoint"] = f"/api/v1/workspaces/ai-providers/{p_id}/models/"
        return Response(providers, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['get'],
        url_path=r'ai-providers/(?P<provider>[^/.]+)/models',
        url_name='ai-provider-models',
        permission_classes=[IsAuthenticatedOr401],
    )
    def ai_provider_models(self, request, provider=None):
        from task.services.provider_catalog import get_provider_spec
        from task.services.model_discovery import ModelDiscoveryService

        spec = get_provider_spec(provider)
        if not spec:
            return Response(
                {"error": f"Unsupported provider: '{provider}'"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        refresh_raw = str(request.query_params.get("refresh", "")).strip().lower()
        force_refresh = refresh_raw in ("1", "true", "yes")
        workspace_id = request.query_params.get("workspace_id")

        resolved_key = None
        if spec.credential_configurable:
            resolved_key = self._resolve_provider_api_key_for_discovery(
                request.user, spec.id, workspace_id=workspace_id
            )

        result = ModelDiscoveryService.discover_models(
            spec.id,
            api_key=resolved_key,
            force_refresh=force_refresh,
        )
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get', 'put', 'patch'], url_path='settings', url_name='settings', permission_classes=[IsAuthenticatedOr401, IsWorkspaceMember])
    def workspace_settings(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        if request.method == 'GET':
            return Response({
                "id": str(workspace.id),
                "name": workspace.name,
                "ai_provider": workspace.ai_provider,
                "ai_model": workspace.ai_model,
                "system_prompt": workspace.system_prompt,
                "context_window_limit": workspace.context_window_limit,
                "institutional_knowledge_enabled": workspace.institutional_knowledge_enabled,
                "policy_engine_enabled": workspace.policy_engine_enabled,
                "workflow_execution_enabled": workspace.workflow_execution_enabled,
                "allow_admin_member_management": workspace.allow_admin_member_management,
            }, status=status.HTTP_200_OK)

        # PUT/PATCH: Only ADMIN or OWNER can update workspace settings
        if not has_workspace_permission(request.user, workspace, PERM_SETTINGS_EDIT):
            return Response(
                {"error": "Permission Denied: Only workspace ADMIN or OWNER can modify workspace settings."},
                status=status.HTTP_403_FORBIDDEN
            )

        allow_admin_member_management = request.data.get("allow_admin_member_management")
        if allow_admin_member_management is not None:
            if get_user_workspace_role(request.user, workspace) != ROLE_OWNER:
                return Response(
                    {"error": "Permission Denied: Only the workspace OWNER can modify Admin member-management restrictions."},
                    status=status.HTTP_403_FORBIDDEN
                )
            workspace.allow_admin_member_management = bool(allow_admin_member_management)

        ai_provider = request.data.get("ai_provider")
        ai_model = request.data.get("ai_model")
        system_prompt = request.data.get("system_prompt")
        context_window_limit = request.data.get("context_window_limit")
        institutional_knowledge_enabled = request.data.get("institutional_knowledge_enabled")
        policy_engine_enabled = request.data.get("policy_engine_enabled")
        workflow_execution_enabled = request.data.get("workflow_execution_enabled")

        from task.services.provider_catalog import get_supported_provider_ids
        supported_providers = get_supported_provider_ids()
        if ai_provider is not None:
            normalized_provider = str(ai_provider).strip().lower()
            if normalized_provider not in supported_providers:
                return Response(
                    {"error": f"Unsupported provider: '{ai_provider}'"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            workspace.ai_provider = normalized_provider

        if ai_model is not None:
            trimmed_model = str(ai_model).strip()
            if not trimmed_model:
                return Response(
                    {"error": "AI model cannot be empty. Please select a verified free model."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            workspace.ai_model = trimmed_model

        if system_prompt is not None:
            trimmed = str(system_prompt).strip()
            if not trimmed:
                return Response(
                    {"error": "System prompt cannot be empty. Please enter valid instructions."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            workspace.system_prompt = trimmed

        if context_window_limit is not None:
            try:
                workspace.context_window_limit = int(context_window_limit)
            except ValueError:
                return Response(
                    {"error": "Context window limit must be an integer."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        if institutional_knowledge_enabled is not None:
            workspace.institutional_knowledge_enabled = bool(institutional_knowledge_enabled)

        if policy_engine_enabled is not None:
            workspace.policy_engine_enabled = bool(policy_engine_enabled)

        if workflow_execution_enabled is not None:
            workspace.workflow_execution_enabled = bool(workflow_execution_enabled)

        workspace.save()
        mongo_store.sync_workspace(workspace)
        return Response({
            "id": str(workspace.id),
            "name": workspace.name,
            "ai_provider": workspace.ai_provider,
            "ai_model": workspace.ai_model,
            "system_prompt": workspace.system_prompt,
            "context_window_limit": workspace.context_window_limit,
            "institutional_knowledge_enabled": workspace.institutional_knowledge_enabled,
            "policy_engine_enabled": workspace.policy_engine_enabled,
            "workflow_execution_enabled": workspace.workflow_execution_enabled,
            "allow_admin_member_management": workspace.allow_admin_member_management,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='dm', url_name='dm', permission_classes=[IsAuthenticatedOr401, IsWorkspaceMember])
    def dm(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        if workspace.is_archived:
            return Response(
                {"error": "Cannot access an archived workspace."},
                status=status.HTTP_403_FORBIDDEN
            )

        message = request.data.get("message")
        history = request.data.get("history", [])

        # Validate message
        if not message or not isinstance(message, str):
            return Response(
                {"error": "Message is required and must be a string."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if len(message) > 5000:
            return Response(
                {"error": "Message exceeds the maximum limit of 5000 characters."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate history (accept longer conversations and keep a sliding window of the latest 10 turns)
        if not isinstance(history, list):
            return Response(
                {"error": "History must be a list of conversation turns."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if len(history) > 50:
            return Response(
                {"error": "History exceeds the maximum limit of 50 turns."},
                status=status.HTTP_400_BAD_REQUEST
            )
        history = history[-10:]

        for turn in history:
            if not isinstance(turn, dict):
                return Response(
                    {"error": "Each history turn must be an object."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            role = turn.get("role")
            content = turn.get("content")
            if role not in ["user", "assistant"]:
                return Response(
                    {"error": f"Invalid role: '{role}'. Only 'user' and 'assistant' roles are allowed."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not isinstance(content, str):
                return Response(
                    {"error": "History content must be plain strings."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            # Ensure no nested objects/arrays in the turn dict, only "role" and "content" fields
            if set(turn.keys()) - {"role", "content"}:
                return Response(
                    {"error": "History turns can only contain 'role' and 'content' fields."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        provider_name = workspace.ai_provider or "simulated"
        model_name = workspace.ai_model or "dev-mock"

        # Resolve provider
        from task.services.model_provider import get_model_provider_by_name
        try:
            model_provider, is_real = get_model_provider_by_name(provider_name)
        except ValueError as err:
            return Response(
                {"error": f"Unsupported provider: '{provider_name}'."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if is_real and (not workspace.ai_model or workspace.ai_model.strip() == "dev-mock"):
            return Response(
                {
                    "error": f"No valid model selected for '{provider_name}'. Please choose a model in Workspace Settings.",
                    "detail": f"Workspace '{workspace.name}' is set to provider '{provider_name}' but has ai_model='{model_name}'."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Resolve API credentials for real providers
        resolved_key = None
        if is_real:
            from task.models import UserProviderCredential
            from task.utils.encryption import decrypt_value
            try:
                cred = UserProviderCredential.objects.get(user=request.user, provider=provider_name)
                resolved_key = decrypt_value(cred.encrypted_api_key)
            except UserProviderCredential.DoesNotExist:
                # Fallback to workspace owner
                try:
                    cred = UserProviderCredential.objects.get(user=workspace.owner, provider=provider_name)
                    resolved_key = decrypt_value(cred.encrypted_api_key)
                except (UserProviderCredential.DoesNotExist, AttributeError):
                    resolved_key = None

                # Secondary fallback to workspace Admin
                if not resolved_key:
                    admin_memberships = workspace.memberships.filter(role='ADMIN').select_related('user')
                    for membership in admin_memberships:
                        try:
                            cred = UserProviderCredential.objects.get(user=membership.user, provider=provider_name)
                            resolved_key = decrypt_value(cred.encrypted_api_key)
                            if resolved_key:
                                break
                        except UserProviderCredential.DoesNotExist:
                            continue

                if not resolved_key:
                    return Response(
                        {"error": f"API key for '{provider_name}' is not configured. Please add it in Provider Settings."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            except Exception:
                return Response(
                    {"error": "Failed to decrypt provider API key."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )

        system_instruction = (
            "You are Surge Suite's Read-Only Workspace Assistant.\n"
            "You can inspect authorized workspace information using read-only database and MCP capabilities.\n\n"
            "CRITICAL GROUNDING & SAFETY RULES:\n"
            "1. You MUST NOT:\n"
            "   - create records\n"
            "   - modify records\n"
            "   - delete records\n"
            "   - book laboratories\n"
            "   - cancel bookings\n"
            "   - escalate grievances\n"
            "   - submit grievances or certificates\n"
            "   - approve commands\n"
            "   - execute shell commands\n"
            "   - perform any other state-changing operation\n"
            "2. If the user asks for an action that changes state (e.g. 'book a lab', 'submit a complaint', 'run a command', 'create a certificate'), politely explain that DM is strictly read-only and that they must use the Task system for state-changing actions.\n"
            "3. Never invent or hallucinate workspace data. Only claim information that was obtained from an authorized database or MCP read operation.\n"
            "4. If information cannot be retrieved or no matching records exist, clearly say that no matching records were found.\n\n"
            "TOOL CALL FORMAT:\n"
            "To call a read-only tool, respond with a JSON object:\n"
            "{\n"
            "  \"tool_call\": {\n"
            "    \"name\": \"tool_name\",\n"
            "    \"arguments\": {}\n"
            "  }\n"
            "}\n\n"
            "FINAL ANSWER FORMAT:\n"
            "When you have the required workspace data (or for purely general informational conversation), provide a helpful natural-language markdown response without wrapping in a tool call JSON object."
        )
        if workspace.system_prompt and workspace.system_prompt.strip():
            system_instruction += f"\n\nWORKSPACE SPECIFIC INSTRUCTIONS:\n{workspace.system_prompt}"

        # Initialize MCP registry and ReadOnlyToolExecutor
        from task.services.mcp.registry import MCPRegistry
        from task.services.read_only_tool_executor import ReadOnlyToolExecutor
        from task.services.dm_artifact_service import DMArtifactService

        mcp_registry = MCPRegistry(user=request.user, workspace=workspace, require_context=True)
        try:
            mcp_registry.initialize_servers(user=request.user)
        except Exception:
            pass

        executor = ReadOnlyToolExecutor(user=request.user, workspace=workspace, mcp_registry=mcp_registry)
        available_tools = executor.get_read_only_tools()

        # Format available tools
        tool_descriptions = []
        for t in available_tools:
            tool_descriptions.append(
                f"- Tool: {t['name']}\n"
                f"  Type: {t.get('type', 'read_only')}\n"
                f"  Description: {t.get('description', '')}\n"
                f"  Arguments Schema: {json.dumps(t.get('input_schema', {}))}"
            )
        tools_block = "AVAILABLE READ-ONLY TOOLS:\n" + ("\n".join(tool_descriptions) if tool_descriptions else "None")

        try:
            context_res = ContextService.get_context(workspace.id, request.user.id)
            context_block = context_res.get("formatted_prompt_block", "")
        except Exception:
            context_block = ""

        # Construct prompt
        prompt_parts = []
        if context_block:
            prompt_parts.append(context_block)
        prompt_parts.append(tools_block)

        for turn in history:
            role_label = "User" if turn["role"] == "user" else "Assistant"
            prompt_parts.append(f"{role_label}: {turn['content']}")
        prompt_parts.append(f"User: {message}")
        prompt = "\n\n".join(prompt_parts)

        # Execution loop
        data_sources = []
        last_structured_data = None
        last_topic = "Workspace Data"
        loop_turns = []
        max_steps = 4
        step = 0
        final_message = ""
        mode_used = "READ_ONLY"

        # Check intent for direct refusal if state mutation is requested in simulated mode or prompt
        msg_lower = message.lower()
        is_mutation_prompt = any(k in msg_lower for k in [
            "book lab", "book a lab", "create a booking", "cancel booking", "cancel my booking",
            "submit grievance", "create grievance", "escalate grievance", "escalate my grievance",
            "request certificate", "create certificate", "submit certificate", "cancel certificate",
            "create maintenance", "submit maintenance ticket", "close ticket",
            "execute command", "run command", "rm ", "drop table"
        ])

        if is_mutation_prompt and not is_real:
            mcp_registry.shutdown()
            return Response({
                "message": "I can inspect and show you existing workspace records, but I cannot perform state-changing actions from DM. Please use the Tasks system for actions such as creating bookings, submitting grievances, or requesting certificates.",
                "provider": provider_name,
                "model": model_name,
                "mode": mode_used,
                "access_mode": "READ_ONLY",
                "data_sources": [],
                "artifact": None
            }, status=status.HTTP_200_OK)

        def _is_transient_provider_error(err_text: str) -> bool:
            if not err_text or not err_text.startswith("Error:"):
                return False
            err_lower = err_text.lower()
            transient_markers = (
                "status code 429",
                "status code 502",
                "status code 503",
                "status code 504",
                "read timed out",
                "connecttimeout",
                "connectionerror",
                "failed to connect to model provider",
            )
            return any(marker in err_lower for marker in transient_markers)

        def _classify_provider_error(err_text: str) -> str:
            if not err_text:
                return "The AI provider returned an empty response."
            err_lower = err_text.lower()
            if "status code 429" in err_lower:
                return "The AI provider rate limit was reached. Please wait a moment or switch models in Settings."
            if "status code 401" in err_lower or "status code 403" in err_lower:
                return "AI provider authentication failed. Please verify the configured API key in Settings."
            if "status code 404" in err_lower:
                return "The selected AI model was not found on the provider. Please choose an available model in Settings."
            if "no gemini model selected" in err_lower or "no model selected" in err_lower:
                return "No AI model is selected for this workspace. Please choose a model in Settings."
            if any(m in err_lower for m in ("read timed out", "connecttimeout", "connectionerror", "failed to connect to model provider")):
                return "Connection to the AI provider timed out. Please try again."
            return "The AI provider returned an unexpected error. Please verify your provider configuration."

        def _call_provider_with_retry(prompt_text: str):
            out, m = model_provider.generate(
                prompt_text,
                system_instruction=system_instruction,
                api_key=resolved_key,
                model=model_name
            )
            if is_real and _is_transient_provider_error(out):
                import time
                time.sleep(1.5)
                out, m = model_provider.generate(
                    prompt_text,
                    system_instruction=system_instruction,
                    api_key=resolved_key,
                    model=model_name
                )
            return out, m

        def _extract_tool_call(text: str):
            if not text:
                return None
            import re
            decoder = json.JSONDecoder()
            candidates = []
            if text.startswith("{") and text.endswith("}"):
                candidates.append(text)
            candidates.extend(re.findall(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL))
            for cand in candidates:
                try:
                    obj = json.loads(cand)
                    if isinstance(obj, dict) and isinstance(obj.get("tool_call"), dict):
                        return obj["tool_call"]
                except Exception:
                    continue
            # Balanced scan for embedded JSON objects (handles nested arguments)
            idx = 0
            while idx < len(text):
                brace_pos = text.find("{", idx)
                if brace_pos == -1:
                    break
                try:
                    obj, _ = decoder.raw_decode(text, brace_pos)
                    if isinstance(obj, dict) and isinstance(obj.get("tool_call"), dict):
                        return obj["tool_call"]
                except Exception:
                    pass
                idx = brace_pos + 1
            return None

        try:
            while step < max_steps:
                step += 1
                current_prompt = prompt
                if loop_turns:
                    current_prompt += "\n\n" + "\n\n".join(loop_turns)

                output, mode = _call_provider_with_retry(current_prompt)
                if mode:
                    mode_used = mode

                if not output or output.startswith("Error:"):
                    mcp_registry.shutdown()
                    return Response(
                        {
                            "error": "Unable to reach the selected AI provider. Check your provider configuration.",
                            "detail": _classify_provider_error(output)
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                clean_output = output.strip()
                parsed_tool_call = _extract_tool_call(clean_output)

                # If in simulated mode and user asked for workspace data but model didn't call tool, help guide it
                if not parsed_tool_call and not is_real:
                    if any(w in msg_lower for w in ["grievance", "complaint"]):
                        parsed_tool_call = {"name": "workspace_data.list_grievances", "arguments": {}}
                    elif any(w in msg_lower for w in ["lab", "booking", "laboratory"]):
                        parsed_tool_call = {"name": "workspace_data.list_lab_bookings", "arguments": {}}
                    elif any(w in msg_lower for w in ["certificate", "bonafide"]):
                        parsed_tool_call = {"name": "workspace_data.list_certificate_requests", "arguments": {}}
                    elif any(w in msg_lower for w in ["maintenance", "ticket", "facility"]):
                        parsed_tool_call = {"name": "workspace_data.list_maintenance_tickets", "arguments": {}}
                    elif any(w in msg_lower for w in ["task", "execution"]):
                        parsed_tool_call = {"name": "workspace_data.list_tasks", "arguments": {}}
                    elif any(w in msg_lower for w in ["approval", "approved", "pending approval"]):
                        parsed_tool_call = {"name": "workspace_data.list_approvals", "arguments": {}}
                    elif any(w in msg_lower for w in ["request", "my requests"]):
                        parsed_tool_call = {"name": "workspace_data.list_requests", "arguments": {}}

                if parsed_tool_call and step < max_steps:
                    tool_name = parsed_tool_call.get("name", "")
                    tool_args = parsed_tool_call.get("arguments", {})

                    # Track data source
                    if "." in tool_name:
                        prefix, rest = tool_name.split(".", 1)
                        if prefix == "workspace_data":
                            data_sources.append({"type": "database", "source": rest})
                        else:
                            data_sources.append({"type": "mcp", "server": prefix})
                    else:
                        data_sources.append({"type": "builtin", "tool": tool_name})

                    # Execute read-only tool
                    tool_result = executor.execute(tool_name, tool_args)
                    last_structured_data = tool_result
                    last_topic = tool_name.split(".")[-1].replace("_", " ").title()

                    loop_turns.append(f"Assistant Tool Call: {json.dumps({'tool_call': parsed_tool_call})}")
                    loop_turns.append(f"Tool Result ({tool_name}): {json.dumps(tool_result)}")
                    continue
                elif parsed_tool_call and step >= max_steps:
                    # Synthesize a final natural-language answer instead of leaking raw tool_call JSON
                    synth_prompt = (
                        current_prompt
                        + "\n\nProvide your final natural-language markdown answer to the user based on the tool results collected so far. Do NOT output a tool_call JSON."
                    )
                    synth_out, synth_mode = _call_provider_with_retry(synth_prompt)
                    if synth_mode:
                        mode_used = synth_mode
                    if synth_out and not synth_out.startswith("Error:") and not _extract_tool_call(synth_out.strip()):
                        final_message = synth_out.strip()
                    elif last_structured_data is not None:
                        final_message = f"Here is the workspace data retrieved for **{last_topic}**:\n```json\n{json.dumps(last_structured_data, indent=2)}\n```"
                    else:
                        final_message = "I reached the maximum lookup steps for this request. Please try asking a more specific question."
                    break
                else:
                    # Final response reached
                    final_message = clean_output
                    break

        finally:
            mcp_registry.shutdown()

        # Handle mutation intent in simulated mode if not refused
        if is_mutation_prompt and not is_real and ("task" not in final_message.lower() and "cannot" not in final_message.lower() and "read-only" not in final_message.lower()):
            final_message = "I can inspect and show you existing workspace records, but I cannot perform state-changing actions from DM. Please use the Tasks system for actions such as creating bookings, submitting grievances, or requesting certificates."

        # If simulated mode with tool results and plain mock message was generated, produce a natural response
        if not is_real and last_structured_data and (final_message.startswith("[Simulated Response]") or not final_message):
            if "grievances" in last_structured_data:
                g_list = last_structured_data["grievances"]
                if not g_list:
                    final_message = "You have no grievances filed in this workspace."
                else:
                    final_message = f"You have {len(g_list)} grievance(s):\n" + "\n".join([f"- **{g.get('subject')}** (Status: {g.get('status')}, Dept: {g.get('department') or 'General'})" for g in g_list])
            elif "lab_bookings" in last_structured_data:
                b_list = last_structured_data["lab_bookings"]
                if not b_list:
                    final_message = "You have no laboratory bookings in this workspace."
                else:
                    final_message = f"You have {len(b_list)} laboratory booking(s):\n" + "\n".join([f"- **{b.get('lab_name')}** on {b.get('date')} ({b.get('start_time')} - {b.get('end_time')}) [Status: {b.get('status')}]" for b in b_list])
            elif "certificate_requests" in last_structured_data:
                c_list = last_structured_data["certificate_requests"]
                if not c_list:
                    final_message = "You have no certificate requests in this workspace."
                else:
                    final_message = f"You have {len(c_list)} certificate request(s):\n" + "\n".join([f"- **{c.get('certificate_type')}** (Status: {c.get('status')})" for c in c_list])
            elif "maintenance_tickets" in last_structured_data:
                m_list = last_structured_data["maintenance_tickets"]
                if not m_list:
                    final_message = "You have no maintenance tickets in this workspace."
                else:
                    final_message = f"You have {len(m_list)} maintenance ticket(s):\n" + "\n".join([f"- **{m.get('category')}** at {m.get('location')} (Status: {m.get('status')}): {m.get('description')}" for m in m_list])
            elif "tasks" in last_structured_data:
                t_list = last_structured_data["tasks"]
                if not t_list:
                    final_message = "You have no tasks in this workspace."
                else:
                    final_message = f"You have {len(t_list)} task(s) in this workspace:\n" + "\n".join([f"- Task: \"{t.get('problem_statement')}\" (Status: {t.get('status')})" for t in t_list])
            elif "approvals" in last_structured_data:
                a_list = last_structured_data["approvals"]
                if not a_list:
                    final_message = "You have no pending approval requests."
                else:
                    final_message = f"You have {len(a_list)} approval request(s):\n" + "\n".join([f"- Command: `{a.get('sanitized_display_command')}` (Status: {a.get('status')}, Reason: {a.get('reason')})" for a in a_list])
            elif "requests" in last_structured_data:
                r_list = last_structured_data["requests"]
                if not r_list:
                    final_message = "You have no institutional requests in this workspace."
                else:
                    final_message = f"You have {len(r_list)} institutional request(s):\n" + "\n".join([f"- [{r.get('display_id')}] **{r.get('title')}** ({r.get('request_type')}, Status: {r.get('decision_status')})" for r in r_list])
            elif "error" in last_structured_data:
                final_message = f"Could not retrieve data: {last_structured_data['error']}"

        # Check if user requested Markdown export
        artifact = None
        wants_export = any(k in msg_lower for k in [
            "markdown file", "as a markdown", "as markdown", "export as markdown",
            "export these", "export to markdown", "give me markdown", "download as markdown"
        ]) or request.data.get("export") is True

        if wants_export and last_structured_data:
            artifact = DMArtifactService.generate_markdown_artifact(
                last_structured_data,
                topic=last_topic
            )

        # Deduplicate data_sources by type + (source or server or tool)
        unique_sources = []
        seen_keys = set()
        for src in data_sources:
            key = tuple(sorted(src.items()))
            if key not in seen_keys:
                seen_keys.add(key)
                unique_sources.append(src)

        return Response({
            "message": final_message,
            "provider": provider_name,
            "model": model_name,
            "mode": mode_used,
            "access_mode": "READ_ONLY",
            "data_sources": unique_sources,
            "artifact": artifact
        }, status=status.HTTP_200_OK)

    # --- Workspace Skills Management Actions ---

    @action(detail=True, methods=['get', 'post'], url_path='skills', permission_classes=[IsAuthenticatedOr401, IsWorkspaceMember])
    def skills(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        if workspace.is_archived:
            return Response(
                {"error": "Cannot manage skills in an archived workspace."},
                status=status.HTTP_403_FORBIDDEN
            )

        if request.method == 'GET':
            skills_qs = workspace.skills.all()
            serializer = WorkspaceSkillSerializer(skills_qs, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)

        # POST: Create or upload skill (Admin or Owner only)
        is_admin_or_owner = workspace.owner == request.user or workspace.memberships.filter(user=request.user, role='ADMIN').exists()
        if not is_admin_or_owner:
            return Response(
                {"error": "Permission Denied: Only workspace ADMIN or OWNER can create or upload skills."},
                status=status.HTTP_403_FORBIDDEN
            )

        uploaded_file = request.FILES.get('file')
        if uploaded_file:
            orig_name = uploaded_file.name
            if not orig_name.lower().endswith('.md'):
                return Response(
                    {"error": "Skills accept Markdown (.md) files only."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            try:
                content = uploaded_file.read().decode('utf-8')
            except Exception:
                try:
                    uploaded_file.seek(0)
                    content = uploaded_file.read().decode('latin-1')
                except Exception as e:
                    return Response(
                        {"error": f"Failed to read skill file: {str(e)}"},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            if not content.strip():
                return Response(
                    {"error": "Uploaded skill file is empty."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            name = request.data.get('name') or orig_name
            if not name.lower().endswith('.md'):
                name += '.md'
            description = request.data.get('description', '')
        else:
            name = request.data.get('name', '').strip()
            description = request.data.get('description', '')
            content = request.data.get('content', '').strip()

            if not name:
                return Response(
                    {"error": "Skill name is required."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not name.lower().endswith('.md'):
                name += '.md'
            if not content:
                return Response(
                    {"error": "Skill markdown content is required."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        skill, created = WorkspaceSkill.objects.update_or_create(
            workspace=workspace,
            name=name,
            defaults={
                'description': description,
                'content': content,
            }
        )

        serializer = WorkspaceSkillSerializer(skill)
        return Response(serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @action(detail=True, methods=['delete'], url_path=r'skills/(?P<skill_id>[^/.]+)', permission_classes=[IsAuthenticatedOr401, IsWorkspaceAdminOrOwner])
    def remove_skill(self, request, pk=None, skill_id=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        skill = get_object_or_404(WorkspaceSkill, workspace=workspace, id=skill_id)
        skill.delete()
        return Response({"success": True, "message": "Skill removed successfully."}, status=status.HTTP_200_OK)

    # --- Workspace Context Management Actions ---

    @action(detail=True, methods=['get', 'post'], url_path='context', permission_classes=[IsAuthenticatedOr401, IsWorkspaceMember])
    def context(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        if workspace.is_archived:
            return Response(
                {"error": "Cannot access context in an archived workspace."},
                status=status.HTTP_403_FORBIDDEN
            )

        if request.method == 'GET':
            items = workspace.context_items.filter(is_active=True, is_archived=False)
            serializer = WorkspaceContextItemSerializer(items, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)

        # POST: Create manual text context or upload document (Viewer blocked)
        is_viewer = workspace.owner != request.user and workspace.memberships.filter(user=request.user, role='VIEWER').exists()
        if is_viewer:
            return Response(
                {"error": "Permission Denied: Read-only VIEWER role cannot upload or add context items."},
                status=status.HTTP_403_FORBIDDEN
            )

        uploaded_file = request.FILES.get('file')
        if uploaded_file:
            from .services.context_extractor import ContextExtractor, ContextExtractionError
            try:
                raw_bytes = uploaded_file.read()
                extraction_res = ContextExtractor.extract_from_bytes(
                    raw_bytes=raw_bytes,
                    filename=uploaded_file.name,
                    custom_mime=uploaded_file.content_type
                )
            except ContextExtractionError as err:
                return Response(
                    {"error": f"Document extraction failed: {str(err)}"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            name = request.data.get('name') or extraction_res['original_filename']
            context_type = request.data.get('context_type', 'REFERENCE')
            if context_type not in ['USER_CONTEXT', 'REFERENCE', 'INSTITUTIONAL_REFERENCE']:
                context_type = 'REFERENCE'

            uploaded_file.seek(0)
            context_item = WorkspaceContextItem.objects.create(
                workspace=workspace,
                creator=request.user,
                name=name,
                context_type=context_type,
                source_type='FILE_UPLOAD',
                raw_file=uploaded_file,
                original_filename=extraction_res['original_filename'],
                mime_type=extraction_res['mime_type'],
                content_hash=extraction_res['content_hash'],
                file_size=extraction_res['file_size'],
                normalized_content=extraction_res['normalized_content'],
                metadata=extraction_res['metadata'],
                verification_metadata={
                    "is_verified": False,
                    "uploaded_by": request.user.username,
                }
            )
            serializer = WorkspaceContextItemSerializer(context_item)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        else:
            # Manual text entry
            content = request.data.get('content', '').strip()
            if not content:
                return Response(
                    {"error": "Context content cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            name = request.data.get('name', '').strip() or "Manual Context"
            context_type = request.data.get('context_type', 'USER_CONTEXT')
            if context_type not in ['USER_CONTEXT', 'REFERENCE', 'INSTITUTIONAL_REFERENCE']:
                context_type = 'USER_CONTEXT'

            import hashlib
            raw_bytes = content.encode('utf-8')
            content_hash = hashlib.sha256(raw_bytes).hexdigest()

            context_item = WorkspaceContextItem.objects.create(
                workspace=workspace,
                creator=request.user,
                name=name,
                context_type=context_type,
                source_type='MANUAL_TEXT',
                original_filename="",
                mime_type="text/plain",
                content_hash=content_hash,
                file_size=len(raw_bytes),
                normalized_content=content,
                metadata={"char_count": len(content), "line_count": len(content.splitlines())},
                verification_metadata={
                    "is_verified": False,
                    "entered_by": request.user.username,
                }
            )
            serializer = WorkspaceContextItemSerializer(context_item)
            return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path=r'context/(?P<context_id>[^/.]+)', permission_classes=[IsAuthenticatedOr401, IsWorkspaceMember])
    def remove_context(self, request, pk=None, context_id=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        item = get_object_or_404(WorkspaceContextItem, workspace=workspace, id=context_id)

        # Check permissions: item creator, workspace ADMIN, or OWNER (VIEWER blocked)
        is_owner = workspace.owner == request.user
        is_creator = item.creator == request.user
        user_membership = workspace.memberships.filter(user=request.user).first()
        user_role = 'OWNER' if is_owner else (user_membership.role if user_membership else 'VIEWER')

        if user_role == 'VIEWER':
            return Response(
                {"error": "Permission Denied: Read-only VIEWER role cannot delete context items."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Check item creator role: only OWNER can delete OWNER-created files
        item_creator_is_owner = (item.creator == workspace.owner)
        if item_creator_is_owner and not is_owner:
            return Response(
                {"error": "Permission Denied: Only the workspace OWNER can delete items created/uploaded by the OWNER."},
                status=status.HTTP_403_FORBIDDEN
            )

        item_creator_membership = workspace.memberships.filter(user=item.creator).first() if item.creator else None
        item_creator_is_admin = (item_creator_membership and item_creator_membership.role == 'ADMIN')
        if item_creator_is_admin and not is_owner and not is_creator:
            return Response(
                {"error": "Permission Denied: Only the admin creator or workspace OWNER can delete this item."},
                status=status.HTTP_403_FORBIDDEN
            )

        if not is_owner and not is_creator and user_role != 'ADMIN':
            return Response(
                {"error": "Permission Denied: Only the creator, workspace ADMIN, or OWNER can delete this context item."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Soft delete / archive
        item.is_active = False
        item.is_archived = True
        item.save()
        return Response({"success": True, "message": "Context item removed successfully."}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='context/summary', permission_classes=[IsAuthenticatedOr401, IsWorkspaceMember])
    def context_summary(self, request, pk=None):
        workspace = get_object_or_404(Workspace, pk=pk)
        self.check_object_permissions(request, workspace)

        from .services.context_service import ContextService
        context_data = ContextService.get_context(workspace.id, request.user.id)
        instructions_data = ContextService.get_workspace_instructions(workspace.id, request.user.id)
        return Response({
            "context": context_data,
            "instructions": instructions_data,
        }, status=status.HTTP_200_OK)
