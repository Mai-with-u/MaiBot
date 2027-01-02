import chibiCheer from '@/assets/annual-report/chibi-cheer.webp'
import chibiCompute from '@/assets/annual-report/chibi-compute.webp'
import chibiHugfish from '@/assets/annual-report/chibi-hugfish.webp'
import chibiMeme from '@/assets/annual-report/chibi-meme.webp'
import chibiNightowl from '@/assets/annual-report/chibi-nightowl.webp'
import chibiWave from '@/assets/annual-report/chibi-wave.webp'

export type ChibiPose = 'wave' | 'nightowl' | 'hugfish' | 'meme' | 'compute' | 'cheer'

export const CHIBI_POSE_SRC: Record<ChibiPose, string> = {
  wave: chibiWave,
  nightowl: chibiNightowl,
  hugfish: chibiHugfish,
  meme: chibiMeme,
  compute: chibiCompute,
  cheer: chibiCheer,
}

export const BUDDY_LINES: readonly string[] = [
  '被你戳到芽芽啦！这一年聊得超开心',
  '连聊这么久，麦麦早就离不开你了',
  '凌晨抱紧小月亮陪你一起守夜呢',
  '点留念的话我给你跳高举小鱼欢呼！',
  '快让我拿着放大镜看看是谁又造新梗',
  '你的每件小事我都抱紧记进档案啦',
  '敲键盘烧掉的脑细胞都变成共同回忆',
  '这个灵魂称号是不是超贴合你',
  '明年的小约定拉钩盖章不许反悔',
  '快把带我贴纸与立绘的海报存下来！',
]
