// 基础数据（团队 / 项目 / 用户）接口封装：数据来源为后端数据库，页面不再持有 mock。
import { ApiError, downloadBlob, req } from "@/lib/client";

export interface TeamRow {
  id: number;
  name: string;
  leader: string | null;
  leader_user_id: number | null;
  note: string | null;
  status: number;
  pinned: number;
  members: number;
  vm_count: number;
  // 后端判定：我是管理员，或本团队在任负责人（内置/停用团队除外）
  can_manage: boolean;
}

export interface UserRow {
  id: number;
  username: string;
  display_name: string;
  email: string | null;
  role: string;
  role_label: string;
  team_id: number | null;
  team_name: string | null;
  status: number;
  pinned: number;
  last_login_at: string | null;
  last_login_ip: string | null;
}

export interface UserPayload {
  display_name: string;
  email: string;
  role: string;
  team_id: number | null;
  status?: number;
}

export interface NewUserPayload extends UserPayload {
  username: string;
  password: string;
}

// 负责人是用户档案引用，不再是自由文本
export interface TeamPayload {
  name: string;
  leader_user_id: number | null;
  note: string;
}

export const fetchTeams = () => req<TeamRow[]>("/teams");
export const createTeam = (body: TeamPayload) =>
  req<TeamRow>("/teams", { method: "POST", body: JSON.stringify(body) });
export const updateTeam = (id: number, body: TeamPayload) =>
  req<TeamRow>(`/teams/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const setTeamStatus = (id: number, status: number) =>
  req<TeamRow>(`/teams/${id}`, { method: "PATCH", body: JSON.stringify({ status }) });
export const deleteTeam = (id: number) =>
  req<{ ok: boolean; detached_members: number }>(`/teams/${id}`, { method: "DELETE" });

// 成员维护：负责人自助，后端只改 users.team_id，不动角色/密码/启停，也不碰 VM 归属
export const addTeamMember = (teamId: number, userId: number) =>
  req<TeamRow>(`/teams/${teamId}/members`, { method: "POST", body: JSON.stringify({ user_id: userId }) });
export const removeTeamMember = (teamId: number, userId: number) =>
  req<TeamRow>(`/teams/${teamId}/members/${userId}`, { method: "DELETE" });

// ---------------------------------------------------------------- 项目（第一百一十一轮）
//
// 与团队同一套形状，唯一的差别在成员：一个用户可同时属于多个项目，所以接口额外下发
// member_ids，页面按这份 id 名单筛人，而不是像团队那样回头看 users.team_id。

export interface ProjectRow {
  id: number;
  name: string;
  leader: string | null;
  leader_user_id: number | null;
  note: string | null;
  status: number;
  members: number;
  /** 归属该项目的机器数，判据与 TeamRow.vm_count 同构（第一百一十三轮） */
  vm_count: number;
  member_ids: number[];
  can_manage: boolean;
}

export interface ProjectPayload {
  name: string;
  leader_user_id: number | null;
  note: string;
}

export const fetchProjects = () => req<ProjectRow[]>("/projects");
export const createProject = (body: ProjectPayload) =>
  req<ProjectRow>("/projects", { method: "POST", body: JSON.stringify(body) });
export const updateProject = (id: number, body: ProjectPayload) =>
  req<ProjectRow>(`/projects/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const setProjectStatus = (id: number, status: number) =>
  req<ProjectRow>(`/projects/${id}`, { method: "PATCH", body: JSON.stringify({ status }) });
export const deleteProject = (id: number) =>
  req<{ ok: boolean; detached_members: number }>(`/projects/${id}`, { method: "DELETE" });

// 成员维护：负责人自助，后端只动 project_members 那张关联表，不碰人的档案、团队归属与台账
export const addProjectMember = (projectId: number, userId: number) =>
  req<ProjectRow>(`/projects/${projectId}/members`, { method: "POST", body: JSON.stringify({ user_id: userId }) });
export const removeProjectMember = (projectId: number, userId: number) =>
  req<ProjectRow>(`/projects/${projectId}/members/${userId}`, { method: "DELETE" });

export const fetchUsers = () => req<UserRow[]>("/users");
export const createUser = (body: NewUserPayload) =>
  req<UserRow>("/users", { method: "POST", body: JSON.stringify(body) });
export const updateUser = (id: number, body: UserPayload) =>
  req<UserRow>(`/users/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const setUserStatus = (id: number, status: number) =>
  req<UserRow>(`/users/${id}`, { method: "PATCH", body: JSON.stringify({ status }) });
export const resetPassword = (id: number, password: string) =>
  req<{ ok: boolean }>(`/users/${id}/password`, { method: "PUT", body: JSON.stringify({ password }) });
export const deleteUser = (id: number) =>
  req<{ ok: boolean }>(`/users/${id}`, { method: "DELETE" });

// ---------------------------------------------------------------- 批量导入

export interface ImportRowError {
  line: number;
  message: string;
}

export interface ImportReport {
  ok: boolean;
  count: number;
  errors: ImportRowError[];
}

// xlsx 是二进制，转 base64 塞进 JSON 请求体：省掉一份 multipart 依赖，
// 也让口令与文件走同一只请求
const toBase64 = (file: File) =>
  new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1] ?? "");
    reader.onerror = () => reject(new ApiError(0, "文件读不出来，请重新选择"));
    reader.readAsDataURL(file);
  });

export const downloadUserTemplate = () =>
  downloadBlob("/users/import/template", "AssetRealm_用户导入模板.xlsx");

export const validateUserImport = async (file: File) =>
  req<ImportReport>("/users/import/validate", {
    method: "POST",
    body: JSON.stringify({ filename: file.name, content_b64: await toBase64(file) }),
  });

export const runUserImport = async (file: File, password: string) =>
  req<ImportReport>("/users/import", {
    method: "POST",
    body: JSON.stringify({ filename: file.name, content_b64: await toBase64(file), password }),
  });
