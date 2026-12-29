import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { api } from "../api";
import { formatBrandTitle } from "../formatBrandTitle";
import { BrandTitle } from "./BrandTitle";
import { useTheme } from "../hooks/useTheme";
import type { Theme } from "../theme";
import type { AppConfig, Task } from "../types";
import { ConfigDrawer } from "./ConfigDrawer";
import { DocumentsConfigureModal } from "./DocumentsConfigureModal";
import { DocumentsListModal } from "./DocumentsListModal";
import { KnowledgeGraphModal } from "./KnowledgeGraphModal";
import { SyncProgressModal } from "./SyncProgressModal";
import { TaskListItem } from "./TaskListItem";
import {
  AppearanceIcon,
  ChevronIcon,
  DocumentsIcon,
  KnowledgeGraphIcon,
  LogoutIcon,
  McpIcon,
  ModelIcon,
  NewTaskIcon,
  SettingsIcon,
  SkillIcon,
  CloseIcon,
  SearchIcon,
  GuardrailIcon,
  SidebarToggleIcon,} from "./SidebarIcons";

type DrawerKind = "skill" | "mcp" | "model" | "appearance" | "documents" | null;

const THEME_OPTIONS = ["Light", "Dark"] as const;
const DOCUMENTS_OPTIONS = ["Projects", "Drawings", "Configure"] as const;

function themeToLabel(theme: Theme): string {
  return theme === "light" ? "Light" : "Dark";
}

function labelToTheme(label: string): Theme {
  return label === "Light" ? "light" : "dark";
}

interface Props {
  userId: string;
  tasks: Task[];
  activeTask: Task | null;
  config: AppConfig | null;
  drawer: DrawerKind;
  open: boolean;
  knowledgeGraphEnabled?: boolean;
  onClose: () => void;
  onNewTask: () => void;
  onSelectTask: (id: string) => void;
  onOpenDrawer: (kind: DrawerKind) => void;
  onCloseDrawer: () => void;
  onPatchTask: (taskId: string, patch: Partial<Task>) => void | Promise<void>;
  onDeleteTask: (taskId: string) => void;
  onLogout: () => void;
  onPatchKnowledgeGraphEnabled?: (enabled: boolean) => void | Promise<void>;
  sidebarResizing?: boolean;
  onSidebarResizeStart?: (e: ReactPointerEvent<HTMLDivElement>) => void;
  onSidebarResizeReset?: () => void;
  onCollapse?: () => void;
}

export function Sidebar({
  userId,
  tasks,
  activeTask,
  config,
  drawer,
  open,
  knowledgeGraphEnabled = true,
  onClose,
  onNewTask,
  onSelectTask,
  onOpenDrawer,
  onCloseDrawer,
  onPatchTask,
  onDeleteTask,
  onLogout,
  onPatchKnowledgeGraphEnabled,
  sidebarResizing = false,
  onSidebarResizeStart,
  onSidebarResizeReset,
  onCollapse,
}: Props) {
  const skillBtnRef = useRef<HTMLButtonElement>(null);
  const mcpBtnRef = useRef<HTMLButtonElement>(null);
  const modelBtnRef = useRef<HTMLButtonElement>(null);
  const appearanceBtnRef = useRef<HTMLButtonElement>(null);
  const documentsBtnRef = useRef<HTMLButtonElement>(null);
  const settingsSectionRef = useRef<HTMLDivElement>(null);
  const [settingsExpanded, setSettingsExpanded] = useState(false);
  const [settingsMenuMaxHeight, setSettingsMenuMaxHeight] = useState<number | undefined>();
  const [knowledgeGraphOpen, setKnowledgeGraphOpen] = useState(false);
  const [documentsConfigureOpen, setDocumentsConfigureOpen] = useState(false);
  const [documentsListOpen, setDocumentsListOpen] = useState(false);
  const [documentsListKind, setDocumentsListKind] = useState<"project" | "drawing">("project");
  const [documentsSyncBusy, setDocumentsSyncBusy] = useState(false);
  const [documentsSyncMessage, setDocumentsSyncMessage] = useState<string | null>(null);
  const [documentsSyncProgress, setDocumentsSyncProgress] = useState<{
    file?: string | null;
    file_i?: number | null;
    file_n?: number | null;
    page?: number | null;
    page_n?: number | null;
    pct?: number | null;
    aggregated?: boolean | null;
  } | null>(null);
  const [documentsSyncPopupOpen, setDocumentsSyncPopupOpen] = useState(false);
  const { theme, setTheme } = useTheme();
  const skills = activeTask?.skills ?? config?.default_skills ?? [];
  const mcpServers = activeTask?.mcp_servers ?? config?.default_mcp_servers ?? [];
  const modelName = activeTask?.model_name ?? config?.default_model ?? "";
  const projectTitle = formatBrandTitle(config?.projectName ?? "agent");
  const brandTitle = formatBrandTitle(config?.projectName ?? "agent", userId);
  const brandMenuRef = useRef<HTMLDivElement>(null);
  const [brandMenuOpen, setBrandMenuOpen] = useState(false);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const searchRequestRef = useRef(0);
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchResults, setSearchResults] = useState<Task[] | null>(null);
  const [searchBusy, setSearchBusy] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const trimmedSearchQuery = searchQuery.trim();
  const searchActive = searchOpen && trimmedSearchQuery.length > 0;
  const visibleTasks = searchActive ? (searchResults ?? []) : tasks;
  const pinnedTasks = visibleTasks.filter((task) => task.pinned);
  const regularTasks = visibleTasks.filter((task) => !task.pinned);
  const modelOptions = config?.models ?? [];

  function collapseSettings() {
    setBrandMenuOpen(false);
    setSettingsExpanded(false);
    onCloseDrawer();
  }


  useLayoutEffect(() => {
    if (!settingsExpanded) {
      setSettingsMenuMaxHeight(undefined);
      return;
    }

    function updateSettingsMenuMaxHeight() {
      const section = settingsSectionRef.current;
      if (!section) return;
      const top = section.getBoundingClientRect().top;
      setSettingsMenuMaxHeight(Math.max(160, Math.floor(top - 16)));
    }

    updateSettingsMenuMaxHeight();
    window.addEventListener("resize", updateSettingsMenuMaxHeight);
    return () => window.removeEventListener("resize", updateSettingsMenuMaxHeight);
  }, [settingsExpanded]);

  useEffect(() => {
    if (!settingsExpanded) return;

    function onPointerDown(e: MouseEvent) {
      const target = e.target;
      if (!(target instanceof Element)) return;
      if (settingsSectionRef.current?.contains(target)) return;
      if (target.closest(".config-popover")) return;
      if (
        target.closest(
          ".modal-overlay, .knowledge-graph-modal, .documents-configure-modal, .documents-doc-list-modal, .sync-progress-modal",
        )
      ) {
        return;
      }
      collapseSettings();
    }

    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") collapseSettings();
    }

    document.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [settingsExpanded, onCloseDrawer]);

  async function handleDocumentsAction(choice: string) {
    if (choice === "Configure") {
      setDocumentsConfigureOpen(true);
      onCloseDrawer();
      return;
    }
    if (choice === "Projects") {
      setDocumentsListKind("project");
      setDocumentsListOpen(true);
      onCloseDrawer();
      return;
    }
    if (choice === "Drawings") {
      setDocumentsListKind("drawing");
      setDocumentsListOpen(true);
      onCloseDrawer();
      return;
    }
    if (choice !== "Sync") return;

    setDocumentsSyncPopupOpen(true);
    setDocumentsSyncBusy(true);
    setDocumentsSyncMessage("Documents 동기화를 시작합니다…");
    try {
      const result = await api.syncDocuments(false, modelName || undefined);
      const status = result.status;
      // Match agentic-work: only ``unchanged`` means nothing to do.
      // ``ready`` here would incorrectly stop a just-queued job before polling.
      if (status === "error") {
        setDocumentsSyncBusy(false);
        setDocumentsSyncMessage(result.error || "Documents 동기화에 실패했습니다.");
      } else if (status === "unchanged") {
        setDocumentsSyncBusy(false);
        setDocumentsSyncMessage(
          result.message || "No files changed since last run. Nothing to update.",
        );
      } else {
        setDocumentsSyncBusy(true);
        setDocumentsSyncMessage(
          result.message || "Documents 동기화를 백그라운드에서 실행 중입니다.",
        );
      }
    } catch (err) {
      setDocumentsSyncBusy(false);
      setDocumentsSyncMessage(
        err instanceof Error ? err.message : "Documents 동기화에 실패했습니다.",
      );
    }
  }

  useEffect(() => {
    if (!documentsSyncBusy && !documentsSyncPopupOpen) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function pollDocumentsSync() {
      try {
        const next = await api.getDocumentsStatus();
        if (cancelled) return;
        const busy = next.status === "queued" || next.status === "running";
        setDocumentsSyncBusy(busy);
        if (next.progress) {
          setDocumentsSyncProgress(next.progress);
        }
        if (busy) {
          setDocumentsSyncMessage(
            next.message || "Documents 동기화를 백그라운드에서 실행 중입니다.",
          );
          timer = setTimeout(pollDocumentsSync, 1500);
          return;
        }
        if (next.status === "ready" || next.status === "unchanged") {
          setDocumentsSyncMessage(next.message || "Documents 동기화가 완료되었습니다.");
        } else if (next.status === "idle") {
          setDocumentsSyncMessage(
            next.message || documentsSyncMessage || "Documents 동기화가 완료되었습니다.",
          );
        } else {
          setDocumentsSyncMessage(next.error || "Documents 동기화에 실패했습니다.");
        }
      } catch {
        if (cancelled) return;
        if (documentsSyncBusy) {
          timer = setTimeout(pollDocumentsSync, 4000);
        }
      }
    }

    void pollDocumentsSync();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [documentsSyncBusy, documentsSyncPopupOpen]);


  function closeSearch() {
    searchRequestRef.current += 1;
    setSearchOpen(false);
    setSearchQuery("");
    setSearchResults(null);
    setSearchBusy(false);
    setSearchError(null);
  }

  function toggleSearch() {
    if (searchOpen) {
      closeSearch();
      return;
    }
    collapseSettings();
    setBrandMenuOpen(false);
    setSearchOpen(true);
  }

  useEffect(() => {
    if (!searchOpen) return;
    searchInputRef.current?.focus();
  }, [searchOpen]);

  useEffect(() => {
    if (!searchOpen) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      closeSearch();
    }
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [searchOpen]);

  useEffect(() => {
    if (!searchActive) {
      setSearchResults(null);
      setSearchBusy(false);
      setSearchError(null);
      return;
    }
    const localMatches = tasks.filter((task) =>
      (task.title || "").toLocaleLowerCase().includes(trimmedSearchQuery.toLocaleLowerCase()),
    );
    setSearchResults(localMatches);
    setSearchBusy(true);
    setSearchError(null);
    const requestId = ++searchRequestRef.current;
    const timer = window.setTimeout(() => {
      void api
        .searchTasks(trimmedSearchQuery)
        .then((data) => {
          if (searchRequestRef.current !== requestId) return;
          setSearchResults(data.tasks ?? []);
        })
        .catch((err) => {
          if (searchRequestRef.current !== requestId) return;
          setSearchError(err instanceof Error ? err.message : "검색에 실패했습니다.");
        })
        .finally(() => {
          if (searchRequestRef.current !== requestId) return;
          setSearchBusy(false);
        });
    }, 220);
    return () => window.clearTimeout(timer);
  }, [searchActive, trimmedSearchQuery, tasks]);

  function renderTask(task: Task, hidePinBadge = false) {
    return (
      <TaskListItem
        key={task.id}
        task={task}
        active={activeTask?.id === task.id}
        hidePinBadge={hidePinBadge}
        snippet={searchActive ? task.snippet : null}
        onSelect={() => {
          collapseSettings();
          closeSearch();
          onSelectTask(task.id);
        }}
        onDelete={() => onDeleteTask(task.id)}
        onRename={(title) => onPatchTask(task.id, { title })}
        onTogglePin={() => onPatchTask(task.id, { pinned: !task.pinned })}
      />
    );
  }

  function toggleDrawer(kind: Exclude<DrawerKind, null>) {
    onOpenDrawer(drawer === kind ? null : kind);
  }

  function handleDrawerClose() {
    onCloseDrawer();
  }

  function handleSettingApplied() {
    setSettingsExpanded(false);
  }


  function toggleBrandMenu() {
    if (brandMenuOpen) {
      setBrandMenuOpen(false);
      return;
    }
    collapseSettings();
    closeSearch();
    setBrandMenuOpen(true);
  }

  useEffect(() => {
    if (!brandMenuOpen) return;

    function onPointerDown(e: MouseEvent) {
      const target = e.target;
      if (!(target instanceof Element)) return;
      if (brandMenuRef.current?.contains(target)) return;
      setBrandMenuOpen(false);
    }

    function onKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      setBrandMenuOpen(false);
    }

    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [brandMenuOpen]);

  return (
    <>
      <aside className={`sidebar${open ? " sidebar-panel-open" : ""}`}>
        <div className="sidebar-header">
          <div className="brand-row">
            <div className="brand-menu-wrap" ref={brandMenuRef}>
              <button
                type="button"
                className={`brand brand-menu-btn${brandMenuOpen ? " is-open" : ""}`}
                title={projectTitle}
                aria-label={`${projectTitle} 메뉴`}
                aria-haspopup="menu"
                aria-expanded={brandMenuOpen}
                onClick={toggleBrandMenu}
              >
                <span className="brand-menu-label">
                  <BrandTitle title={projectTitle} />
                </span>
                <ChevronIcon className="brand-menu-chevron" />
              </button>
              {brandMenuOpen && (
                <div className="brand-menu" role="menu" aria-label={`${projectTitle} 메뉴`}>
                  <div className="brand-menu-user" title={userId}>
                    {userId}
                  </div>
                  <button
                    type="button"
                    className="brand-menu-item"
                    role="menuitem"
                    disabled={!knowledgeGraphEnabled}
                    title={
                      knowledgeGraphEnabled
                        ? "Conversation Map 보기"
                        : "Conversation Map이 꺼져 있습니다"
                    }
                    onClick={() => {
                      if (!knowledgeGraphEnabled) return;
                      collapseSettings();
                      setKnowledgeGraphOpen(true);
                    }}
                  >
                    <KnowledgeGraphIcon className="sidebar-icon" />
                    <span>Graph</span>
                  </button>
                </div>
              )}
            </div>
            <div className="sidebar-header-actions">
              <button
                type="button"
                className="sidebar-close-btn"
                aria-label="메뉴 닫기"
                onClick={onClose}
              >
                <CloseIcon className="sidebar-icon" />
              </button>
              {onCollapse && (
                <button
                  type="button"
                  className="brand-collapse-btn"
                  aria-label="사이드바 숨기기"
                  title="사이드바 숨기기"
                  onClick={() => {
                    collapseSettings();
                    onCollapse();
                  }}
                >
                  <SidebarToggleIcon className="sidebar-icon" />
                </button>
              )}
              <button
                type="button"
                className={`brand-search-btn${searchOpen ? " is-active" : ""}`}
                aria-label="이전 task 검색"
                aria-pressed={searchOpen}
                title="검색"
                onClick={toggleSearch}
              >
                <SearchIcon className="sidebar-icon" />
              </button>
              <button
                type="button"
                className="brand-logout-btn"
                aria-label="나가기"
                title="나가기"
                onClick={onLogout}
              >
                <LogoutIcon className="sidebar-icon" />
              </button>
            </div>
          </div>
          {searchOpen && (
            <div className="task-search">
              <SearchIcon className="task-search-icon" />
              <input
                ref={searchInputRef}
                type="search"
                className="task-search-input"
                value={searchQuery}
                placeholder="이전 task 검색"
                aria-label="이전 task 검색"
                autoComplete="off"
                onChange={(e) => setSearchQuery(e.target.value)}
              />
              {searchQuery && (
                <button
                  type="button"
                  className="task-search-clear"
                  aria-label="검색어 지우기"
                  onClick={() => {
                    setSearchQuery("");
                    searchInputRef.current?.focus();
                  }}
                >
                  <CloseIcon className="sidebar-icon" />
                </button>
              )}
            </div>
          )}
        </div>

        <button
          type="button"
          className="sidebar-menu-btn"
          onClick={() => {
            collapseSettings();
            onNewTask();
          }}
        >
          <NewTaskIcon className="sidebar-icon" />
          <span>New task</span>
        </button>

        <div className="task-list">
          {searchActive && searchError && (
            <div className="task-search-status is-error">{searchError}</div>
          )}
          {searchActive && !searchError && searchBusy && visibleTasks.length === 0 && (
            <div className="task-search-status">검색 중…</div>
          )}
          {searchActive &&
            !searchError &&
            !searchBusy &&
            visibleTasks.length === 0 && (
              <div className="task-search-status">검색 결과가 없습니다</div>
            )}
          {pinnedTasks.length > 0 && (
            <div className="task-list-section">
              <div className="section-label">{searchActive ? "검색 결과" : "Pinned"}</div>
              {pinnedTasks.map((task) => renderTask(task, true))}
            </div>
          )}
          {regularTasks.length > 0 && (
            <div className="task-list-section">
              {searchActive && pinnedTasks.length === 0 && (
                <div className="section-label">검색 결과</div>
              )}
              {!searchActive && pinnedTasks.length > 0 && (
                <div className="section-label">Tasks</div>
              )}
              {regularTasks.map((task) => renderTask(task))}
            </div>
          )}
        </div>

        <button
          ref={modelBtnRef}
          type="button"
          className={`sidebar-menu-btn${drawer === "model" ? " is-active" : ""}`}
          aria-expanded={drawer === "model"}
          aria-haspopup="dialog"
          title={modelName || "Model"}
          disabled={!activeTask}
          onClick={() => {
            setSettingsExpanded(false);
            if (drawer === "model") {
              onCloseDrawer();
            } else {
              onOpenDrawer("model");
            }
          }}
        >
          <ModelIcon className="sidebar-icon" />
          <span>{modelName || "Model"}</span>
        </button>

        <div
          ref={settingsSectionRef}
          className={`sidebar-section${settingsExpanded ? " is-expanded" : ""}`}
        >
          <button
            type="button"
            className={`section-toggle${settingsExpanded ? " is-active" : ""}`}
            aria-expanded={settingsExpanded}
            aria-haspopup="menu"
            onClick={() => {
              if (settingsExpanded) {
                collapseSettings();
                return;
              }
              setBrandMenuOpen(false);
              onCloseDrawer();
              setSettingsExpanded(true);
            }}
          >
            <SettingsIcon className="sidebar-icon" />
            <span>Settings</span>
            <ChevronIcon className="section-chevron" />
          </button>
          {settingsExpanded && (
            <div
              className="sidebar-section-body sidebar-settings-menu"
              role="menu"
              aria-label="Settings"
              style={settingsMenuMaxHeight ? { maxHeight: settingsMenuMaxHeight } : undefined}
            >
              <button
                ref={skillBtnRef}
                type="button"
                className={`sidebar-menu-btn${drawer === "skill" ? " is-active" : ""}`}
                aria-expanded={drawer === "skill"}
                aria-haspopup="dialog"
                onClick={() => toggleDrawer("skill")}
                disabled={!activeTask}
              >
                <SkillIcon className="sidebar-icon" />
                <span>Skill ({skills.length})</span>
              </button>
              <button
                ref={mcpBtnRef}
                type="button"
                className={`sidebar-menu-btn${drawer === "mcp" ? " is-active" : ""}`}
                aria-expanded={drawer === "mcp"}
                aria-haspopup="dialog"
                onClick={() => toggleDrawer("mcp")}
                disabled={!activeTask}
              >
                <McpIcon className="sidebar-icon" />
                <span>MCP ({mcpServers.length})</span>
              </button>
              <label className="sidebar-menu-btn settings-toggle">
                <GuardrailIcon className="sidebar-icon" />
                <span>Guardrail</span>
                <input
                  type="checkbox"
                  checked={activeTask?.guardrail_enabled ?? false}
                  disabled={!activeTask}
                  onChange={(e) => {
                    if (!activeTask) return;
                    onPatchTask(activeTask.id, {
                      guardrail_enabled: e.target.checked,
                    });
                    handleSettingApplied();
                  }}
                />
              </label>
              <label className="sidebar-menu-btn settings-toggle">
                <KnowledgeGraphIcon className="sidebar-icon" />
                <span>Conversation Map</span>
                <input
                  type="checkbox"
                  checked={knowledgeGraphEnabled}
                  onChange={(e) => {
                    const enabled = e.target.checked;
                    void (async () => {
                      try {
                        await onPatchKnowledgeGraphEnabled?.(enabled);
                      } finally {
                        handleSettingApplied();
                      }
                    })();
                  }}
                />
              </label>
              <button
                ref={documentsBtnRef}
                type="button"
                className={`sidebar-menu-btn${drawer === "documents" || documentsSyncBusy ? " is-active" : ""}`}
                aria-expanded={drawer === "documents"}
                aria-haspopup="dialog"
                title={documentsSyncMessage ?? "Documents"}
                onClick={() => toggleDrawer("documents")}
              >
                <DocumentsIcon className="sidebar-icon" />
                <span>{documentsSyncBusy ? "Documents (Syncing…)" : "Documents"}</span>
              </button>
              <button
                ref={appearanceBtnRef}
                type="button"
                className={`sidebar-menu-btn${drawer === "appearance" ? " is-active" : ""}`}
                aria-expanded={drawer === "appearance"}
                aria-haspopup="dialog"
                onClick={() => toggleDrawer("appearance")}
              >
                <AppearanceIcon className="sidebar-icon" />
                <span>Appearance ({themeToLabel(theme)})</span>
              </button>
            </div>
          )}
        </div>

        {onSidebarResizeStart && (
          <div
            className={`sidebar-resizer${sidebarResizing ? " is-active" : ""}`}
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize task panel"
            title="Drag to resize · double-click to reset"
            onPointerDown={onSidebarResizeStart}
            onDoubleClick={onSidebarResizeReset}
          />
        )}
      </aside>

      {drawer === "skill" && config && activeTask && (
        <ConfigDrawer
          title="Skill"
          options={config.skills}
          selected={skills}
          anchorEl={skillBtnRef.current}
          onChange={(next) => activeTask && onPatchTask(activeTask.id, { skills: next })}
          onClose={handleDrawerClose}
        />
      )}
      {drawer === "mcp" && config && activeTask && (
        <ConfigDrawer
          title="MCP"
          options={config.mcp_servers}
          selected={mcpServers}
          anchorEl={mcpBtnRef.current}
          onChange={(next) => activeTask && onPatchTask(activeTask.id, { mcp_servers: next })}
          onClose={handleDrawerClose}
        />
      )}
      {drawer === "model" && config && activeTask && (
        <ConfigDrawer
          title="Model"
          options={modelOptions}
          selected={modelName ? [modelName] : []}
          mode="single"
          anchorEl={modelBtnRef.current}
          onChange={(next) =>
            activeTask && next[0] && onPatchTask(activeTask.id, { model_name: next[0] })
          }
          onClose={onCloseDrawer}
        />
      )}
      {drawer === "appearance" && (
        <ConfigDrawer
          title="Appearance"
          options={[...THEME_OPTIONS]}
          selected={[themeToLabel(theme)]}
          mode="single"
          anchorEl={appearanceBtnRef.current}
          onChange={(next) => {
            if (next[0]) setTheme(labelToTheme(next[0]));
          }}
          onClose={handleDrawerClose}
        />
      )}
      {drawer === "documents" && (
        <ConfigDrawer
          title="Documents"
          options={[...DOCUMENTS_OPTIONS]}
          selected={[]}
          mode="single"
          anchorEl={documentsBtnRef.current}
          onChange={(next) => {
            if (next[0]) void handleDocumentsAction(next[0]);
          }}
          onClose={handleDrawerClose}
        />
      )}

      {knowledgeGraphOpen && knowledgeGraphEnabled && (
        <KnowledgeGraphModal
          userId={userId}
          title={`${brandTitle} Conversation Map`}
          onClose={() => setKnowledgeGraphOpen(false)}
        />
      )}

      {documentsConfigureOpen && (
        <DocumentsConfigureModal
          onClose={() => setDocumentsConfigureOpen(false)}
          onFileUploaded={() => {
            void handleDocumentsAction("Sync");
          }}
        />
      )}
      {documentsListOpen && (
        <DocumentsListModal
          kind={documentsListKind}
          onClose={() => setDocumentsListOpen(false)}
        />
      )}
      {documentsSyncPopupOpen && (
        <SyncProgressModal
          title="Documents Sync"
          busy={documentsSyncBusy}
          message={documentsSyncMessage}
          progress={documentsSyncProgress}
          onClose={() => setDocumentsSyncPopupOpen(false)}
        />
      )}
    </>
  );
}
