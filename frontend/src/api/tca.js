import client, { longClient } from './client'

// 知识地图（TCA）：项目管理（§7.1）+ 代码扫描与知识点审核（§7.5）。
// 扫描上传 ZIP：体积可能到 50MB、走 LLM 提取知识点，走长超时客户端。

export const tcaProjectApi = {
  list: () => client.get('/tca/projects'),
  create: (data) => client.post('/tca/projects', data),
  remove: (projectId) => client.post(`/tca/projects/${encodeURIComponent(projectId)}/delete`),
}

export const tcaScanApi = {
  // 上传 ZIP 开始扫描：multipart 表单，字段名 file
  uploadScan: (projectId, zipFile) => {
    const form = new FormData()
    form.append('file', zipFile)
    return longClient.post(`/tca/projects/${encodeURIComponent(projectId)}/scans`, form)
  },
  scanDetail: (scanId) => client.get(`/tca/scans/${encodeURIComponent(scanId)}`),
  // review_status：draft | confirmed | ignored | stale
  listKnowledge: (projectId, reviewStatus = '') =>
    client.get(`/tca/projects/${encodeURIComponent(projectId)}/knowledge`, {
      params: reviewStatus ? { review_status: reviewStatus } : {},
    }),
  updateKnowledge: (knowledgeId, data) =>
    client.patch(`/tca/knowledge/${encodeURIComponent(knowledgeId)}`, data),
  evidenceDetail: (evidenceId) =>
    client.get(`/tca/evidence/${encodeURIComponent(evidenceId)}`),
}

// ASSESS 检测会话（§11.2）：创建会话、作答、提示、参考要点、报告。
// 题面响应不含 rubric；参考要点只能通过 reference 端点查看（会记录 H4）。
export const tcaAssessApi = {
  createSession: (data) => client.post('/tca/sessions', data),
  listSessions: () => client.get('/tca/sessions'),
  sessionDetail: (sessionId) => client.get(`/tca/sessions/${encodeURIComponent(sessionId)}`),
  submitAnswer: (sessionId, data) =>
    client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/answers`, data),
  retryEvaluation: (sessionId, attemptId) =>
    client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/answers/${encodeURIComponent(attemptId)}/retry`),
  requestHint: (sessionId, level) =>
    client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/hints`, { level }),
  clarify: (sessionId) => client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/clarify`),
  viewReference: (sessionId) =>
    client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/reference`),
  pause: (sessionId) => client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/pause`),
  resume: (sessionId) => client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/resume`),
  finish: (sessionId) => client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/finish`),
  confirmLedger: (sessionId) =>
    client.post(`/tca/sessions/${encodeURIComponent(sessionId)}/ledger-confirm`),
}

// RETEST 复测（§9.3 / §11.2）：基于 ASSESS 会话；已暴露题必须变式。
export const tcaRetestApi = {
  create: (data) => client.post('/tca/retest', data),
  detail: (sessionId) => client.get(`/tca/retest/${encodeURIComponent(sessionId)}`),
}

// 账本与导出（§10.5 / §11.3）：Project / Personal Ledger + 等级历史 + Markdown 导出。
export const tcaLedgerApi = {
  project: (projectId) => client.get(`/tca/ledger/project/${encodeURIComponent(projectId)}`),
  personal: () => client.get('/tca/ledger/personal'),
  history: (knowledgeId) =>
    client.get(`/tca/ledger/history/${encodeURIComponent(knowledgeId)}`),
  // 导出 Markdown：kind = project（传 project_id）/ personal / report（传 sessionId）。
  // 注意：<a href> 不走 axios baseURL，必须自带 /api/v1 前缀（验收报告 P1-8）。
  exportUrl: (kind, id = '') =>
    `/api/v1/tca/ledger/export/${kind}${id ? `?session_id=${encodeURIComponent(id)}` : ''}`,
}

// TRAIN 训练（§8.3）：针对性讲解（只讲缺口）+ 练习 + 变式复测 + 学习计划。
// TRAIN 不自动升级；讲解 exposure 与复测证据纪律同 RETEST。
export const tcaTrainApi = {
  create: (data) => client.post('/tca/train', data),
  state: (sessionId) => client.get(`/tca/train/${encodeURIComponent(sessionId)}`),
  teach: (sessionId, data) =>
    client.post(`/tca/train/${encodeURIComponent(sessionId)}/teach`, data),
  teachSeen: (sessionId, eventId) =>
    client.post(`/tca/train/${encodeURIComponent(sessionId)}/teach/${encodeURIComponent(eventId)}/seen`),
  exercise: (sessionId) =>
    client.post(`/tca/train/${encodeURIComponent(sessionId)}/exercise`),
  answer: (sessionId, data) =>
    client.post(`/tca/train/${encodeURIComponent(sessionId)}/answers`, data),
  retest: (sessionId, knowledgeId) =>
    client.post(`/tca/train/${encodeURIComponent(sessionId)}/retest`, { knowledge_id: knowledgeId }),
  // 学习计划（§8.3）：teach → read → practice → retest
  // 验收报告 TCA-BUG-06：axios 默认把数组序列化成 knowledge_ids[]=a，
  // FastAPI 要重复键 knowledge_ids=a；用 URLSearchParams 逐个 append。
  createPlan: (projectId, knowledgeIds) => {
    const params = new URLSearchParams({ project_id: projectId })
    for (const kid of knowledgeIds || []) params.append('knowledge_ids', kid)
    return client.post('/tca/train/plan', null, { params })
  },
  plans: () => client.get('/tca/train/plans'),
  stepDone: (planId, stepId) =>
    client.post(`/tca/train/plans/${encodeURIComponent(planId)}/steps/${encodeURIComponent(stepId)}/done`),
}

// INTERVIEW 压力面（§8.4）：无提示连续深挖；不知道如实记缺口；
// 四维报告不直接改个人五维等级。
export const tcaInterviewApi = {
  create: (data) => client.post('/tca/interview', data),
  state: (sessionId) => client.get(`/tca/interview/${encodeURIComponent(sessionId)}`),
  answer: (sessionId, data) =>
    client.post(`/tca/interview/${encodeURIComponent(sessionId)}/answers`, data),
  finish: (sessionId) =>
    client.post(`/tca/interview/${encodeURIComponent(sessionId)}/finish`),
}

// 作答/讲解归档（§15 Phase 6）：待答题池、完整 question_id 恢复题面、
// 分批上传归档（用户/AI/补问按来源角色，原始 Markdown 保留）、讲解笔记。
export const tcaArchiveApi = {
  // 待答题池：未作答题目，保持 pending_answer
  pending: (projectId) =>
    client.get('/tca/archive/pending', {
      params: projectId ? { project_id: projectId } : {},
    }),
  // 题面与参考答案分开返回
  question: (questionId) =>
    client.get(`/tca/archive/question/${encodeURIComponent(questionId)}`),
  // 分批上传：items = [{ source, content }]，去重追加不覆盖
  archiveAnswers: (questionId, items) =>
    client.post(`/tca/archive/question/${encodeURIComponent(questionId)}/answers`, { items }),
  listAnswers: (questionId) =>
    client.get(`/tca/archive/question/${encodeURIComponent(questionId)}/answers`),
  // 讲解笔记 teaching-note-v2（Markdown 文本，随信封 data.markdown 返回）
  teachingNote: (eventId) =>
    client.get(`/tca/archive/teaching-note/${encodeURIComponent(eventId)}`),
}

// Obsidian 同步（§15 Phase 7，可选集成，默认关闭）。
// 未配置/云端部署时 sync 返回 not_configured——前端如实提示，不假装已同步；
// 无同步能力的替代交付是各页面的 Markdown 导出下载。
export const tcaObsidianApi = {
  status: () => client.get('/tca/obsidian/status'),
  sync: (data) => client.post('/tca/obsidian/sync', data),
}

// AI-COLLAB 协作（§15 Phase 7）：登记任务 → 生成 → 人工确认 → 贡献声明。
export const tcaCollabApi = {
  create: (data) => client.post('/tca/collab', data),
  list: () => client.get('/tca/collab'),
  addTask: (collabId, data) =>
    client.post(`/tca/collab/${encodeURIComponent(collabId)}/tasks`, data),
  listTasks: (collabId) =>
    client.get(`/tca/collab/${encodeURIComponent(collabId)}/tasks`),
  confirmTask: (taskId) =>
    client.post(`/tca/collab/tasks/${encodeURIComponent(taskId)}/confirm`),
  finalize: (collabId) =>
    client.post(`/tca/collab/${encodeURIComponent(collabId)}/finalize`),
}
