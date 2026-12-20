import type { Placement, Step } from 'react-joyride'

export const MEMORY_CONSOLE_OVERVIEW_TOUR_ID = 'memory-console-overview-v1'
export const MEMORY_IMPORT_GUIDE_TOUR_ID = 'memory-import-guide-v1'
export const MEMORY_CORRECTION_GUIDE_TOUR_ID = 'memory-correction-guide-v1'
export const MEMORY_DELETE_GUIDE_TOUR_ID = 'memory-delete-guide-v1'
export const MEMORY_TUNING_GUIDE_TOUR_ID = 'memory-tuning-guide-v1'

function createMemoryTourStep(
  target: string,
  content: string,
  placement: Placement = 'bottom'
): Step {
  return {
    target,
    content,
    placement,
    disableBeacon: true,
    disableOverlayClose: true,
    hideCloseButton: false,
    spotlightClicks: false,
  }
}

export const memoryConsoleOverviewTourSteps: Step[] = [
  createMemoryTourStep(
    '[data-tour="memory-console"]',
    '这里集中查看和维护麦麦保存的长期记忆。长期记忆是跨多次聊天仍会保留，并可能在以后回答时再次使用的信息。',
    'center' as Placement
  ),
  createMemoryTourStep(
    '[data-tour="memory-runtime-status"]',
    '打开更多操作，选择查看记忆状态，可以检查嵌入模型和向量库是否正常工作。',
    'left'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-records"]',
    '记忆查询展示已经实际写入存储的内容，而不是麦麦本次回答时临时生成的文字。你可以查看记忆片段、事实、人物事物及它们之间的关系。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-graph"]',
    '在更多操作中选择打开图谱。图谱用节点表示人物和事物，用连线表示关系。关系证据是形成这条连线时依据的原始记忆片段，可以用来核对麦麦为什么这样理解。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-timeline"]',
    '聊天流就是一个群聊或一段私聊。审计时间线按聊天流记录记忆何时产生、如何变化，适合追查一条记忆是从哪次聊天出现的。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-import"]',
    '导入用于把外部资料或聊天记录变成可查询的记忆。记忆包则把已经整理好的记忆和关联信息保存成文件，便于备份、迁移或分享。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-episodes"]',
    '情景记忆会把一段连续聊天整理成一次完整经历，例如一次出游或一场讨论。它保留事件经过和上下文，不只是单独的一条事实。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-profiles"]',
    '人物画像是麦麦根据多次聊天逐步形成的长期认识，例如一个人的偏好和经历。这里可以查看认识来自哪些聊天，也可以维护别名或人工修正。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-inspection"]',
    '记忆检修用于处理三类问题：内容记错了、某条记忆不该继续使用、搜索时总是找不到合适内容。下一步会说明三种处理方式的区别。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-inspection-modes"]',
    '内容修正用于改正记忆正文；状态维护决定一条记忆是否继续参与搜索、是否需要保护；检索调优调整搜索规则，不会改写记忆内容。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-delete"]',
    '来源表示一条记忆来自哪个文件、导入任务或聊天。删除管理可以按来源批量清理，执行前会列出受影响内容，并保留可以恢复的删除记录。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tab-feedback"]',
    '麦麦回答错误并收到纠错后，系统可能创建修正任务。这里记录任务改了什么；如果修正结果仍不正确，可以回退到修改前的状态。'
  ),
]

export const memoryImportGuideTourSteps: Step[] = [
  createMemoryTourStep(
    '[data-tour="memory-import-transfer-modes"]',
    '导入任务把普通文本、文件或聊天记录处理成新的可查询记忆；记忆包保存的是已经整理好的记忆及其关联信息，主要用于备份、迁移和分享。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-import-create-card"]',
    '日常资料请选择普通导入，可以粘贴文本、上传文件或扫描文件夹。LPMM 选项只用于导入对应记忆工具生成的专用数据，不确定时无需选择。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-import-kind"]',
    '文本适合直接粘贴内容，文件可以一次上传一个或多个，文件夹会让后端扫描指定目录。提交后系统会在后台处理，你可以继续使用其他页面。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-import-content-category"]',
    '资料类别告诉系统这段内容应该怎样理解。叙事资料强调事件经过，事实资料强调稳定信息，语录保留原话，聊天记录保留对话双方和上下文。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-import-parameters"]',
    '并发表示同时处理多少份内容；聊天流归属表示记忆属于哪个群聊或私聊；去重会跳过重复内容；抽取方式决定怎样从原文提炼记忆。不确定时保持默认即可。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-import-submit"]',
    '这里会创建后台导入任务。引导只介绍按钮用途，不会代替你提交资料。',
    'top'
  ),
  createMemoryTourStep(
    '[data-tour="memory-import-queue"]',
    '导入队列就是后台处理清单。运行中表示正在处理，排队中表示尚未开始，最近完成会保留成功或失败结果，方便确认资料是否真正写入。',
    'left'
  ),
  createMemoryTourStep(
    '[data-tour="memory-import-task-detail"]',
    '长文件会被拆成多个较小的内容片段，每个片段称为分块。选中任务后，这里会显示文件和分块的处理进度、失败原因及重试入口。',
    'top'
  ),
]

export const memoryCorrectionGuideTourSteps: Step[] = [
  createMemoryTourStep(
    '[data-tour="memory-correction-card"]',
    '内容修正用于改正已经保存的错误事实、人物关系或人物认识。系统会先生成一份修改清单供你检查，不会在输入请求后立即改写数据。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-correction-request"]',
    '用自然语言说明哪里记错了，以及正确内容是什么。描述越明确，生成的修正计划越容易核对。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-correction-scope"]',
    '修正范围决定要修改普通记忆片段，还是修改系统对某个人的长期认识。选择人物画像时，还需要指定对应人物，避免改到同名对象。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-correction-actions"]',
    '生成预览只会列出准备修改的内容，不会写入数据；确认执行才会真正修改；回滚会尽量恢复到这次修改之前的状态。',
    'top'
  ),
  createMemoryTourStep(
    '[data-tour="memory-correction-preview"]',
    '预览会列出准备写入的新内容，以及修改后不应继续使用的旧内容。联动影响表示这次修改还会使哪些相关关系或人物认识一起发生变化。',
    'left'
  ),
  createMemoryTourStep(
    '[data-tour="memory-correction-history"]',
    '历史计划保留每次修改清单及其结果。待确认表示还没有写入，已执行表示修改已经生效，已回滚表示这次修改已经撤销。',
    'top'
  ),
]

export const memoryDeleteGuideTourSteps: Step[] = [
  createMemoryTourStep(
    '[data-tour="memory-delete-sources"]',
    '来源表示记忆来自哪个文件、导入任务或聊天。按来源删除适合清理某次导入或一批测试资料；只有失去全部原始依据的关联关系才会随之清理。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-delete-preview"]',
    '影响预览会统计准备删除多少条记忆片段、多少条关联关系，以及它们来自哪里。确认范围符合预期后，再由你主动执行删除。',
    'top'
  ),
  createMemoryTourStep(
    '[data-tour="memory-delete-history"]',
    '每次删除都会形成一条操作记录，记录谁在什么时候删除了哪些来源、任务是否完成。可以按删除类型、执行状态、发起人和来源查找。',
    'left'
  ),
  createMemoryTourStep(
    '[data-tour="memory-delete-detail"]',
    '选中记录后可以查看具体删掉了哪些内容，并执行恢复。恢复会让可找回的内容重新生效；永久清除会移除恢复依据，之后无法找回。',
    'top'
  ),
]

export const memoryTuningGuideTourSteps: Step[] = [
  createMemoryTourStep(
    '[data-tour="memory-tuning-create"]',
    '检索就是麦麦根据当前问题寻找相关记忆的过程。调优会用一组示例问题比较不同搜索规则，改善查找效果，不会改写已有记忆。',
    'right'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tuning-parameters"]',
    '准确率优先表示尽量少找错，召回率优先表示尽量少遗漏，平衡目标会兼顾两者。评估强度越高，尝试的规则越多，耗时也可能越长。'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tuning-snapshot"]',
    '当前运行参数是搜索正在使用的规则；推荐参数是本次评估表现更好的候选规则。这里会并列展示两者，便于判断具体改了什么。',
    'left'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tuning-result-details"]',
    '结果详情会展示调整前后的评分和具体规则差异。分数提高表示示例问题的搜索结果更符合预期，只有改善明确时才建议应用。',
    'left'
  ),
  createMemoryTourStep(
    '[data-tour="memory-tuning-tasks"]',
    '最近调优记录展示评估是否仍在运行、是否失败及最终结论。应用推荐结果只会改变之后怎样寻找记忆，不会删除或改写记忆内容。',
    'left'
  ),
]

export const MEMORY_TOUR_DEFINITIONS = [
  [MEMORY_CONSOLE_OVERVIEW_TOUR_ID, memoryConsoleOverviewTourSteps],
  [MEMORY_IMPORT_GUIDE_TOUR_ID, memoryImportGuideTourSteps],
  [MEMORY_CORRECTION_GUIDE_TOUR_ID, memoryCorrectionGuideTourSteps],
  [MEMORY_DELETE_GUIDE_TOUR_ID, memoryDeleteGuideTourSteps],
  [MEMORY_TUNING_GUIDE_TOUR_ID, memoryTuningGuideTourSteps],
] as const
