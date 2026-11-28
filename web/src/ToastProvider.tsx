import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import Alert from '@mui/material/Alert'
import IconButton from '@mui/material/IconButton'
import Snackbar from '@mui/material/Snackbar'
import CloseIcon from '@mui/icons-material/Close'
import type { ReactNode } from 'react'

export type ToastNotice = { message: string; severity: 'success' | 'error' }
export type ToastContextValue = { notify: (notice: ToastNotice) => void }

const ToastContext = createContext<ToastContextValue | null>(null)
export const useToast = (): ToastContextValue => {
  const context = useContext(ToastContext)
  if (!context) throw new Error('useToast must be used within ToastProvider')
  return context
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [current, setCurrent] = useState<ToastNotice | null>(null)
  const currentRef = useRef<ToastNotice | null>(null)
  const queue = useRef<ToastNotice[]>([])
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const clearTimer = useCallback(() => {
    if (timer.current !== null) clearTimeout(timer.current)
    timer.current = null
  }, [])
  useEffect(() => clearTimer, [clearTimer])

  const notify = useCallback((notice: ToastNotice) => {
    if (currentRef.current) queue.current.push(notice)
    else { currentRef.current = notice; setCurrent(notice) }
  }, [])

  const dismiss = useCallback(() => {
    clearTimer()
    currentRef.current = queue.current.shift() ?? null
    setCurrent(currentRef.current)
  }, [clearTimer])

  useEffect(() => {
    if (!current) return
    timer.current = setTimeout(dismiss, 5000)
    return clearTimer
  }, [current, dismiss, clearTimer])

  return <ToastContext.Provider value={{ notify }}>
    {children}
    <Snackbar open={!!current} onClose={(_, reason) => { if (reason !== 'clickaway') dismiss() }} anchorOrigin={{ vertical: 'bottom', horizontal: 'center' }} transitionDuration={0}>
      {current ? <Alert severity={current.severity} role={current.severity === 'error' ? 'alert' : 'status'}
        action={<IconButton aria-label="Close notification" color="inherit" size="small" onClick={event => { event.stopPropagation(); dismiss() }}><CloseIcon fontSize="inherit" /></IconButton>}
        sx={{ '@media (prefers-reduced-motion: reduce)': { transition: 'none' } }}>
        {current.message}
      </Alert> : undefined}
    </Snackbar>
  </ToastContext.Provider>
}
