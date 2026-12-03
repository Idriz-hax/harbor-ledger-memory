import type { ReactNode } from 'react'
import Dialog, { type DialogProps } from '@mui/material/Dialog'
import DialogTitle from '@mui/material/DialogTitle'
import DialogContent from '@mui/material/DialogContent'
import DialogActions from '@mui/material/DialogActions'

type Props = Omit<DialogProps, 'title'> & { title: ReactNode; titleId: string; children: ReactNode; actions?: ReactNode; titleActions?: ReactNode; titleComponent?: 'h1' | 'h2'; titleClassName?: string }
export function UtilityDialog({ title, titleId, children, actions, titleActions, titleComponent, titleClassName, ...props }: Props) {
  return <Dialog {...props} aria-labelledby={titleId} PaperProps={{ ...props.PaperProps, className: `utility-dialog ${props.PaperProps?.className ?? ''}` }}><DialogTitle aria-label={typeof title === 'string' ? title : undefined} component={titleComponent as any} id={titleId} className={titleClassName}>{title}{titleActions}</DialogTitle><DialogContent dividers>{children}</DialogContent>{actions && <DialogActions>{actions}</DialogActions>}</Dialog>
}
