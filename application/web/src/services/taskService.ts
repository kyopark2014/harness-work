import type { AppConfig, Task } from "../types";
import type { CreateTaskDefaults } from "./appDataService";

export const MAX_TASK_TITLE_LENGTH = 50;

export function sortTasks(tasks: Task[]): Task[] {
  return [...tasks].sort((a, b) => {
    if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
    const updatedDiff =
      new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime();
    if (updatedDiff !== 0) return updatedDiff;
    // Tie-break so identical updated_at (e.g. after global settings sync) keeps
    // newer conversations above older ones instead of UUID order.
    return new Date(b.created_at).getTime() - new Date(a.created_at).getTime();
  });
}

/** Most recently updated task, ignoring pin order (for entry / delete fallback). */
export function mostRecentlyUpdatedTask(tasks: Task[]): Task | null {
  if (tasks.length === 0) return null;
  return [...tasks].sort(
    (a, b) =>
      new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime(),
  )[0];
}

export function titleFromPrompt(prompt: string): string {
  return prompt.trim().slice(0, MAX_TASK_TITLE_LENGTH) || "New task";
}

export function buildNewTaskDefaults(
  config: AppConfig,
  _activeTask: Task | null = null,
): CreateTaskDefaults {
  // Model / Guardrail / Memory / Skill / MCP all come from per-user
  // settings.json via /api/config — not from the active task.
  return {
    model_name: config.default_model,
    skills: config.default_skills ?? [],
    mcp_servers: config.default_mcp_servers ?? [],
    guardrail_enabled: config.default_guardrail_enabled ?? false,
    memory_enabled: config.default_memory_enabled ?? true,
    llm_gateway_enabled: false,
  };
}

export function buildFallbackTaskDefaults(config: AppConfig): CreateTaskDefaults {
  return buildNewTaskDefaults(config);
}


/** Client-only composer state — not listed in the sidebar until the first message. */
export function buildDraftTask(config: AppConfig): Task {
  return {
    id: "",
    user_id: "",
    title: "New task",
    runtime_session_id: "",
    model_name: config.default_model ?? "",
    skills: config.default_skills ?? [],
    mcp_servers: config.default_mcp_servers ?? [],
    guardrail_enabled: config.default_guardrail_enabled ?? false,
    memory_enabled: config.default_memory_enabled ?? true,
    llm_gateway_enabled:
      (config as AppConfig & { default_llm_gateway_enabled?: boolean })
        .default_llm_gateway_enabled ?? false,
    pinned: false,
    created_at: "",
    updated_at: "",
  };
}

export function applyPatchToConfigDefaults(
  config: AppConfig,
  patch: Partial<Task>,
): AppConfig {
  return {
    ...config,
    ...(patch.model_name !== undefined
      ? { default_model: patch.model_name }
      : {}),
    ...(patch.skills !== undefined ? { default_skills: patch.skills } : {}),
    ...(patch.mcp_servers !== undefined
      ? { default_mcp_servers: patch.mcp_servers }
      : {}),
    ...(patch.guardrail_enabled !== undefined
      ? { default_guardrail_enabled: patch.guardrail_enabled }
      : {}),
    ...(patch.memory_enabled !== undefined
      ? { default_memory_enabled: patch.memory_enabled }
      : {}),
    ...(patch.llm_gateway_enabled !== undefined
      ? { default_llm_gateway_enabled: patch.llm_gateway_enabled }
      : {}),
  };
}

export function applyTaskTitleFromPrompt(
  tasks: Task[],
  taskId: string,
  prompt: string,
): Task[] {
  return sortTasks(
    tasks.map((task) =>
      task.id === taskId && (task.title === "New task" || !task.title)
        ? {
            ...task,
            title: titleFromPrompt(prompt),
            updated_at: new Date().toISOString(),
          }
        : task,
    ),
  );
}
