<script setup>
import { computed, ref } from 'vue'
import AppIcon from '../shell/AppIcon.vue'

// 双栏交互式工作台预览：严格对齐参考图的示例内容（字节跳动 · 资深产品经理）。
// 左侧能力映射 / 右侧简历 Before-After / 底部 RAG 来源 Chips 可点击查看摘录。
const capabilities = [
  { label: '技术理解', value: 76, tone: 'strong' },
  { label: '业务架构', value: 90, tone: 'strong' },
  { label: '增长策略', value: 84, tone: 'strong' },
  { label: '出海经验', value: 46, tone: 'gap' },
]

const sources = [
  {
    key: 'jd',
    icon: 'search',
    label: '来源：目标 JD 核心诉求',
    detail:
      '目标 JD 明确要求：5 年以上产品经验，具备业务架构、数据驱动与增长策略能力，有跨团队协同落地经验；国际化 / 出海经历为加分项。',
  },
  {
    key: 'exp',
    icon: 'file',
    label: '来源：个人历史项目经验',
    detail:
      '个人历史项目经历已体现：电商增长方向的核心业务重构、需求迭代与留存提升；可进一步补充可量化的业务指标。',
  },
  {
    key: 'bench',
    icon: 'chart',
    label: '行业基准数据参考',
    detail:
      '行业基准：同岗位简历中，带量化结果的表述初筛通过率更高；DAU、次周留存率与迭代周期是常见的高价值指标。',
  },
  {
    key: 'strategy',
    icon: 'target',
    label: '优化策略：强化商业变现描述',
    detail:
      '优化策略：将「负责 / 跟进」类职责描述改写为「主导 + 动作 + 量化结果」的 STAR 表达，并强化商业变现与国际化相关关键词。',
  },
]

// 默认不展开摘录，保持与参考图一致的安静底栏；点击 chip 高亮并查看来源摘录
const activeKey = ref('')
const activeSource = computed(() => sources.find((s) => s.key === activeKey.value) || null)

function pickSource(key) {
  activeKey.value = activeKey.value === key ? '' : key
}
</script>

<template>
  <section class="preview-card" aria-label="工作台预览">
    <header class="preview-head">
      <div>
        <h2 class="preview-title">工作台预览 · 字节跳动 - 资深产品经理（核心匹配分析）</h2>
        <p class="preview-sub">分析基准：目标岗位 JD · 推荐等级：高度匹配</p>
      </div>
      <span class="match-badge">
        <AppIcon name="target" :size="14" :stroke-width="1.6" />
        岗位匹配度 86%
      </span>
    </header>

    <div class="preview-grid">
      <!-- 左栏：岗位要求与能力映射 -->
      <div class="preview-col">
        <h3 class="preview-col-title">岗位要求与能力映射</h3>
        <p class="preview-label">硬性技能 &amp; 拥有技能</p>
        <div class="skill-tags">
          <span class="skill-tag">业务架构</span>
          <span class="skill-tag">数据驱动</span>
          <span class="skill-tag">增长策略</span>
          <span class="skill-tag">跨团队协同</span>
        </div>

        <p class="preview-label">加分项 &amp; 能力映射</p>
        <div class="mapping-grid">
          <ul class="check-list">
            <li class="check-item is-ok">
              <AppIcon name="check" :size="13" class="check-mark" />
              <span>核心经验对齐（5年+产品管理经验）</span>
            </li>
            <li class="check-item is-ok">
              <AppIcon name="check" :size="13" class="check-mark" />
              <span>业务场景契合（电商/增长方向）</span>
            </li>
            <li class="check-item is-gap">
              <AppIcon name="warning" :size="13" class="check-mark" />
              <span>商业化表达（国际化/出海背景较弱）</span>
            </li>
          </ul>

          <div class="cap-bars" aria-label="能力雷达映射">
            <p class="preview-label" style="margin-bottom: 2px">能力雷达映射：技术、业务、管理</p>
            <div v-for="cap in capabilities" :key="cap.label" class="cap-bar-row">
              <span>{{ cap.label }}</span>
              <span class="cap-track">
                <span
                  class="cap-fill"
                  :class="cap.tone === 'gap' ? 'is-gap' : 'is-strong'"
                  :style="{ width: cap.value + '%' }"
                ></span>
              </span>
              <span class="cap-val">{{ cap.value }}</span>
            </div>
          </div>
        </div>
      </div>

      <!-- 右栏：简历优化建议 Before & After -->
      <div class="preview-col">
        <h3 class="preview-col-title">简历优化建议 · Before &amp; After 对比</h3>
        <div class="diff-stack">
          <div class="diff-card diff-card--before">
            <div class="diff-tag">修改前（简历原描述）</div>
            <div class="diff-text">负责产品日常迭代，跟进需求开发，提升核心业务指标和留存。</div>
            <div class="diff-note">问题：表述模糊，缺乏具体量化成果</div>
          </div>
          <div class="diff-card diff-card--after">
            <div class="diff-tag">修改后（AI 优化建议）</div>
            <div class="diff-text">
              主导核心业务重构与增长策略，实现 DAU 提升 24%、次周留存率提升 11%，降低技术迭代周期 15%。
            </div>
            <div class="diff-checks">
              <span>✓ 量化成果突出</span>
              <span>✓ 关键词完美对齐</span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 底部：RAG 事实依据 -->
    <div class="preview-sources">
      <button
        v-for="s in sources"
        :key="s.key"
        class="source-chip"
        :class="{ 'is-active': activeKey === s.key }"
        :aria-pressed="activeKey === s.key"
        @click="pickSource(s.key)"
      >
        <AppIcon :name="s.icon" :size="13" :stroke-width="1.6" />
        {{ s.label }}
      </button>
    </div>
    <div v-if="activeSource" class="source-excerpt">
      <strong>{{ activeSource.label }}</strong> · {{ activeSource.detail }}
    </div>
  </section>
</template>
