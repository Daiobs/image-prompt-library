import { createContext, memo, useContext, useMemo, type ComponentProps } from 'react';
import ReactMarkdown, { type ExtraProps } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import 'katex/dist/katex.min.css';
import { AgentCodeBlock } from './AgentCodeBlock';
import { agentPromptBlock } from '../../utils/playground/agentPromptBlocks';

type FenceProps = ComponentProps<'pre'> & ExtraProps;
interface AnswerProps {
  text: string;
  sourceId?: string;
  onSelectPrompt?: (text: string) => void;
  onOptimizePrompt?: (text: string) => void;
  onGeneratePrompt?: (text: string) => void;
  getGenerationSummary?: (text: string) => string;
  referenceSummary?: string;
  promptSelectionDisabled?: boolean;
}

// Live actions are data, not a new React component type on every keystroke.
// Changing the actual source still resets a pending copy and its confirmation.
const FenceContext = createContext<AnswerProps | null>(null);

function LiveFence({ children, node }: FenceProps) {
  const answer = useContext(FenceContext)!;
  const { text, sourceId, onSelectPrompt, onOptimizePrompt, onGeneratePrompt, getGenerationSummary, referenceSummary, promptSelectionDisabled } = answer;
  const start = node?.position?.start.offset;
  const id = (sourceId || 'answer') + ':' + (start ?? 'unknown');
  const { block, key } = useMemo(() => ({
    block: agentPromptBlock(text, node),
    key: JSON.stringify([id, text.slice(start, node?.position?.end.offset)]),
  }), [text, node, id, start]);
  return <AgentCodeBlock key={key} {...block} sourceId={id} onSelectPrompt={onSelectPrompt}
    onOptimizePrompt={block.actionablePrompt ? onOptimizePrompt : undefined}
    onGeneratePrompt={block.actionablePrompt ? onGeneratePrompt : undefined}
    generationSummary={block.actionablePrompt && block.copyText ? getGenerationSummary?.(block.copyText) : undefined}
    referenceSummary={referenceSummary} promptSelectionDisabled={promptSelectionDisabled}>{children}</AgentCodeBlock>;
}

// Rendering works for saved answers too. mathFormattingPrompt only controls
// instructions sent to the model, not whether an existing formula is readable.
export function AgentMarkdown(props: AnswerProps) {
  return <FenceContext.Provider value={props}><AnswerBody text={props.text} /></FenceContext.Provider>;
}

const AnswerBody = memo(function AnswerBody({ text }: { text: string }) {
  return <div className="agent-markdown"><ReactMarkdown
    remarkPlugins={[remarkGfm, remarkMath]}
    rehypePlugins={[[rehypeKatex, { trust: false, strict: 'ignore', maxExpand: 1000, maxSize: 20 }]]}
    skipHtml
    components={{
      pre: LiveFence,
      a: ({ children, href }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>,
      // Model text cannot cause arbitrary remote image requests. Image results
      // use server-issued handles elsewhere in the workspace.
      img: ({ alt }) => <span className="agent-help">[图片链接：{alt || '未自动加载'}]</span>,
    }}
  >{text}</ReactMarkdown></div>;
});
