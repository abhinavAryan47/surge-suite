const STORAGE_PREFIX = 'dm_history_';
const MAX_STORED_MESSAGES = 50;

function getDefaultStorage() {
  if (typeof window !== 'undefined' && window.sessionStorage) {
    return window.sessionStorage;
  }
  return null;
}

export function loadWorkspaceDmMessages(workspaceId, storage = getDefaultStorage()) {
  if (!workspaceId || !storage) return [];
  try {
    const raw = storage.getItem(`${STORAGE_PREFIX}${workspaceId}`);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

export function saveWorkspaceDmMessages(
  targetWorkspaceId,
  ownerWorkspaceId,
  messages,
  storage = getDefaultStorage()
) {
  // Never persist messages belonging to a different workspace into targetWorkspaceId
  if (!targetWorkspaceId || targetWorkspaceId !== ownerWorkspaceId || !storage) {
    return false;
  }
  try {
    if (Array.isArray(messages) && messages.length > 0) {
      storage.setItem(
        `${STORAGE_PREFIX}${targetWorkspaceId}`,
        JSON.stringify(messages.slice(-MAX_STORED_MESSAGES))
      );
    } else {
      storage.removeItem(`${STORAGE_PREFIX}${targetWorkspaceId}`);
    }
    return true;
  } catch {
    return false;
  }
}
